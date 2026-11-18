/*
 * beacon-send -- transmit one exact 31-byte Tuya Beacon advertising frame
 * on a Linux HCI adapter using raw HCI commands.
 *
 * BlueZ's LEAdvertisement1 API cannot express this frame: it refuses the
 * Flags / Complete Local Name / 128-bit UUID AD types in `Data` and always
 * moves a LocalName into the scan response.  A Tuya Beacon receiver only
 * looks at the advertising payload, so we build the packet ourselves.
 *
 * This binary needs CAP_NET_RAW (and CAP_NET_ADMIN on some kernels):
 *
 *   sudo install -o root -g root -m 0755 beacon-send /usr/local/bin/
 *   sudo setcap cap_net_raw,cap_net_admin+ep /usr/local/bin/beacon-send
 *
 * Usage:
 *   beacon-send <sender-mac> <frame-hex> [hold-ms] [adapter]
 *
 * <sender-mac> is the virtual remote address, e.g. c2:00:11:22:33:44.
 * <frame-hex>  is exactly 31 bytes, e.g. 0201010909...  (no spaces)
 *
 * Build:
 *   cc -O2 -Wall -Wextra -o beacon-send beacon-send.c
 */
#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#ifndef AF_BLUETOOTH
#define AF_BLUETOOTH 31
#endif
#ifndef BTPROTO_HCI
#define BTPROTO_HCI 1
#endif

#define SOL_HCI 0
#define HCI_FILTER 2
#define HCI_CHANNEL_RAW 0
#define HCI_EVENT_PKT 0x04
#define EVT_CMD_COMPLETE 0x0e
#define EVT_CMD_STATUS 0x0f

/* Linux UAPI <bluetooth/hci.h> pieces (headers are not installed here). */
struct sockaddr_hci {
	sa_family_t hci_family;
	unsigned short hci_dev;
	unsigned short hci_channel;
};

struct hci_filter {
	uint32_t type_mask;
	uint32_t event_mask[2];
	uint16_t opcode;
};

static int hexval(int c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	if (c >= 'A' && c <= 'F')
		return c - 'A' + 10;
	return -1;
}

static int parse_hex(const char *text, uint8_t *out, size_t out_len)
{
	size_t n = 0;

	while (*text) {
		int hi, lo;

		if (*text == ':' || *text == '-' || *text == ' ') {
			text++;
			continue;
		}
		hi = hexval((unsigned char)text[0]);
		lo = hi < 0 ? -1 : hexval((unsigned char)text[1]);
		if (hi < 0 || lo < 0 || n >= out_len)
			return -1;
		out[n++] = (uint8_t)((hi << 4) | lo);
		text += 2;
	}
	return n == out_len ? 0 : -1;
}

static int hci_open(int dev)
{
	struct sockaddr_hci addr;
	int fd;

	fd = socket(AF_BLUETOOTH, SOCK_RAW | SOCK_CLOEXEC, BTPROTO_HCI);
	if (fd < 0)
		return -1;

	memset(&addr, 0, sizeof(addr));
	addr.hci_family = AF_BLUETOOTH;
	addr.hci_dev = (unsigned short)dev;
	addr.hci_channel = HCI_CHANNEL_RAW;

	if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
		int saved = errno;

		close(fd);
		errno = saved;
		return -1;
	}
	return fd;
}

/* Returns 0 on success, or the HCI status byte as a positive int. */
static int hci_command(int dev, uint16_t opcode, const uint8_t *params,
		       uint8_t plen, int allow_disabled, int quiet)
{
	struct hci_filter filter;
	struct timeval tv;
	uint8_t packet[4 + 255];
	uint8_t reply[512];
	int fd, status = -1;
	time_t deadline;

	fd = hci_open(dev);
	if (fd < 0) {
		fprintf(stderr, "hci%d: %s\n", dev, strerror(errno));
		return -1;
	}

	memset(&filter, 0, sizeof(filter));
	filter.type_mask = 1u << HCI_EVENT_PKT;
	filter.event_mask[0] = (1u << EVT_CMD_COMPLETE) | (1u << EVT_CMD_STATUS);
	filter.opcode = opcode;
	if (setsockopt(fd, SOL_HCI, HCI_FILTER, &filter, sizeof(filter)) < 0) {
		fprintf(stderr, "hci%d: setsockopt: %s\n", dev, strerror(errno));
		close(fd);
		return -1;
	}

	packet[0] = 0x01;
	packet[1] = (uint8_t)(opcode & 0xff);
	packet[2] = (uint8_t)(opcode >> 8);
	packet[3] = plen;
	memcpy(packet + 4, params, plen);

	if (write(fd, packet, (size_t)plen + 4) < 0) {
		fprintf(stderr, "hci%d: write opcode 0x%04x: %s\n", dev, opcode,
			strerror(errno));
		close(fd);
		return -1;
	}

	deadline = time(NULL) + 5;
	while (time(NULL) <= deadline) {
		ssize_t n;
		fd_set readfds;

		FD_ZERO(&readfds);
		FD_SET(fd, &readfds);
		tv.tv_sec = 0;
		tv.tv_usec = 200000;
		if (select(fd + 1, &readfds, NULL, NULL, &tv) <= 0)
			continue;

		n = read(fd, reply, sizeof(reply));
		if (n < 7)
			continue;
		if (reply[0] == HCI_EVENT_PKT && reply[1] == EVT_CMD_COMPLETE &&
		    reply[4] == packet[1] && reply[5] == packet[2]) {
			status = reply[6];
			break;
		}
		if (reply[0] == HCI_EVENT_PKT && reply[1] == EVT_CMD_STATUS &&
		    reply[5] == packet[1] && reply[6] == packet[2]) {
			status = reply[3];
			break;
		}
	}

	close(fd);
	if (status < 0) {
		fprintf(stderr, "hci%d: opcode 0x%04x timed out\n", dev, opcode);
		return -1;
	}
	if (status && !(allow_disabled && status == 0x0c)) {
		fprintf(stderr, "hci%d: opcode 0x%04x failed, status 0x%02x\n",
			dev, opcode, status);
		return status;
	}
	if (!quiet)
		fprintf(stderr, "hci%d: opcode 0x%04x ok\n", dev, opcode);
	return 0;
}

int main(int argc, char **argv)
{
	static const uint8_t adv_params[15] = {
		0x20, 0x00, 0x20, 0x00, 0x00, 0x01, 0x00,
		0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x07, 0x00
	};
	uint8_t sender[6];
	uint8_t frame[31];
	uint8_t empty_scan_rsp[32];
	uint8_t adv_data[32];
	uint8_t enable = 0x01, disable = 0x00;
	uint8_t random_addr[6];
	int hold_ms = 700, dev = 0, i, enabled = 0;

	if (argc < 3 || argc > 5) {
		fprintf(stderr,
			"usage: %s <sender-mac> <frame-hex> [hold-ms] [hciN]\n",
			argv[0]);
		return 2;
	}
	if (parse_hex(argv[1], sender, sizeof(sender)) < 0) {
		fprintf(stderr, "bad sender address: %s\n", argv[1]);
		return 2;
	}
	if (parse_hex(argv[2], frame, sizeof(frame)) < 0) {
		fprintf(stderr, "frame must be exactly 31 bytes of hex\n");
		return 2;
	}
	if (argc >= 4) {
		char *end = NULL;

		hold_ms = (int)strtol(argv[3], &end, 10);
		if (!end || *end || hold_ms < 0 || hold_ms > 60000) {
			fprintf(stderr, "bad hold time: %s\n", argv[3]);
			return 2;
		}
	}
	if (argc == 5) {
		if (sscanf(argv[4], "hci%d", &dev) != 1 || dev < 0) {
			fprintf(stderr, "bad adapter: %s\n", argv[4]);
			return 2;
		}
	}

	for (i = 0; i < 6; i++)
		random_addr[i] = sender[5 - i];
	memset(empty_scan_rsp, 0, sizeof(empty_scan_rsp));
	adv_data[0] = (uint8_t)sizeof(frame);
	memcpy(adv_data + 1, frame, sizeof(frame));

	/* Stop any previous advertising, then program the exact frame. */
	hci_command(dev, 0x200a, &disable, 1, 1, 1);
	if (hci_command(dev, 0x2005, random_addr, 6, 0, 0) ||
	    hci_command(dev, 0x2006, adv_params, sizeof(adv_params), 0, 0) ||
	    hci_command(dev, 0x2009, empty_scan_rsp, sizeof(empty_scan_rsp), 0, 0) ||
	    hci_command(dev, 0x2008, adv_data, sizeof(adv_data), 0, 0))
		return 1;

	if (hci_command(dev, 0x200a, &enable, 1, 0, 0))
		return 1;
	enabled = 1;

	if (hold_ms > 0)
		usleep((useconds_t)hold_ms * 1000);

	if (enabled)
		hci_command(dev, 0x200a, &disable, 1, 1, 1);

	printf("%s\n", "sent");
	return 0;
}
