"""Bluetooth SIG Mesh support for PlugBeacon.

The mesh crypto, provisioning, proxy and access layers under
``plugbeacon.mesh.btmesh`` are vendored MIT-licensed code from the
bluetooth-mesh-bulbs project (upstream ``btmesh`` by David Simon).  See
``LICENSE-btmesh`` in this directory and ``THIRD_PARTY_NOTICES.md`` at the
project root.

The vendored code is imported lazily.  PlugBeacon keeps working when
``bleak``/``cryptography`` are not installed; only mesh operations then fail
with a clear message.
"""
