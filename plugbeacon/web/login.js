"use strict";

const form = document.getElementById("login-form");
const field = document.getElementById("login-password");
const errorBox = document.getElementById("login-error");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  errorBox.hidden = true;
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const response = await fetch("/api/login", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Requested-With": "PlugBeacon",
      },
      credentials: "same-origin",
      body: JSON.stringify({ password: field.value }),
    });
    let data = {};
    try {
      data = await response.json();
    } catch (error) {
      data = {};
    }
    if (!response.ok) {
      throw new Error(data.error || "Sign-in failed");
    }
    window.location.href = "/";
  } catch (error) {
    errorBox.textContent = error.message || "Sign-in failed";
    errorBox.hidden = false;
    field.select();
  } finally {
    button.disabled = false;
  }
});
