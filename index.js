const LAST_PROFILE_IDENTIFIER_KEY = "xenith-active-profile-v1";
const THEME_STORAGE_KEY = "xenith-theme-v1";
const MAX_BALANCE_CENTS = 1_000_000_000_000;
const PREVIEW_BANK_NAME = "Xenith";

const screens = {
  home: document.querySelector("#home-screen"),
  login: document.querySelector("#login-screen"),
  admin: document.querySelector("#admin-screen"),
  dashboard: document.querySelector("#dashboard-screen"),
};
const actionDialog = document.querySelector("#action-dialog");
const reviewDialog = document.querySelector("#review-dialog");
const actionForm = document.querySelector("#action-form");
const profileForm = document.querySelector("#profile-form");
const toast = document.querySelector("#toast");

let currentIdentifier = null;
let currentProfile = null;
let rememberedIdentifier = null;
let authMode = "register";
let actionType = "deposit";
let pendingAction = null;
let balanceHidden = false;
let toastTimer;
let lookupRequest = 0;
let adminCustomers = [];
let selectedAdminCustomer = null;

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function apiRequest(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      method: options.method || "GET",
      credentials: "same-origin",
      headers: options.body === undefined ? {} : { "Content-Type": "application/json" },
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
  } catch (error) {
    throw new ApiError("Xenith could not reach its account service. Start it with Start Xenith.bat in the project folder.", 0);
  }

  let result = {};
  try {
    result = await response.json();
  } catch (error) {
    if (response.ok) throw new ApiError("The server returned an unreadable response.", response.status);
  }
  if (!response.ok) {
    const detail = result && result.detail;
    throw new ApiError(typeof detail === "string" ? detail : "The request could not be completed.", response.status);
  }
  return result;
}

function normalizeProfileIdentifier(value) {
  const identifier = value.trim();
  if (identifier.includes("@")) return identifier.toLowerCase();
  let phone = identifier.replace(/[\s().-]/g, "");
  if (phone.startsWith("00")) phone = `+${phone.slice(2)}`;
  if (/^[1-9]\d{7,14}$/.test(phone)) phone = `+${phone}`;
  return phone;
}

function isEmailIdentifier(identifier) {
  return identifier.length <= 254 && /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(identifier);
}

function isPhoneIdentifier(identifier) {
  return /^\+[1-9]\d{7,14}$/.test(identifier);
}

function formatMoney(cents) {
  return new Intl.NumberFormat("en-NG", {
    style: "currency",
    currency: "NGN",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(cents / 100);
}

function showTransferReceipt(receipt) {
  document.querySelector("#receipt-status").textContent = receipt.status;
  document.querySelector("#receipt-reference").textContent = receipt.reference;
  document.querySelector("#receipt-date").textContent = new Intl.DateTimeFormat("en-NG", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(receipt.date));
  document.querySelector("#receipt-sender").textContent = receipt.senderName;
  document.querySelector("#receipt-sender-account").textContent = receipt.senderAccount;
  document.querySelector("#receipt-sender-contact").textContent =
    [receipt.senderEmail, receipt.senderPhone].filter(Boolean).join(" · ") || "Not provided";
  document.querySelector("#receipt-recipient").textContent = receipt.recipientName;
  document.querySelector("#receipt-bank").textContent = receipt.bankName;
  document.querySelector("#receipt-recipient-account").textContent = receipt.recipientAccount;
  document.querySelector("#receipt-amount").textContent = formatMoney(receipt.amountCents);
  document.querySelector("#receipt-fee").textContent = formatMoney(receipt.feeCents);
  document.querySelector("#receipt-total").textContent = formatMoney(receipt.totalCents);
  document.querySelector("#receipt-note").textContent = receipt.note || "—";
  document.querySelector("#receipt-note-line").hidden = !receipt.note;
  document.querySelector("#receipt-dialog").showModal();
}

async function openSavedReceipt(reference) {
  try {
    const result = await apiRequest(`/api/receipts/${encodeURIComponent(reference)}`);
    showTransferReceipt(result.receipt);
  } catch (error) {
    showToast(error.message);
  }
}

function amountToCents(value) {
  const normalized = value.trim();
  if (!/^\d{1,12}(?:\.\d{1,2})?$/.test(normalized)) return null;
  const [whole, fraction = ""] = normalized.split(".");
  const cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  return Number.isSafeInteger(cents) && cents > 0 ? cents : null;
}

function resetPinVisibility(container) {
  container.querySelectorAll("[data-pin-toggle]").forEach((button) => {
    const input = document.getElementById(button.getAttribute("aria-controls"));
    const label = button.dataset.pinLabel
      || (button.getAttribute("aria-label") || "Show PIN").replace(/^(Show|Hide) /, "");
    if (!input) return;
    button.dataset.pinLabel = label;
    input.type = "password";
    button.classList.remove("is-visible");
    button.setAttribute("aria-label", `Show ${label}`);
    button.setAttribute("aria-pressed", "false");
    if (!button.querySelector("svg")) button.textContent = "Show";
  });
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("visible");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toast.classList.remove("visible"), 4000);
}

function showScreen(name) {
  Object.entries(screens).forEach(([key, screen]) => {
    screen.hidden = key !== name;
  });
  window.scrollTo({ top: 0, behavior: "smooth" });
  if (name === "dashboard" && currentProfile) {
    document.querySelector("#overview").hidden = false;
    document.querySelector("#account-page").hidden = true;
    document.querySelector("#page-title").textContent = "Overview";
    renderDashboard();
  }
}

function formatAdminDate(value, dateOnly = false) {
  if (!value) return "Not provided";
  const date = new Date(dateOnly ? `${value}T12:00:00` : value);
  if (Number.isNaN(date.getTime())) return "Not provided";
  return new Intl.DateTimeFormat("en-NG", dateOnly
    ? { day: "numeric", month: "short", year: "numeric" }
    : { dateStyle: "medium", timeStyle: "short" }).format(date);
}

function showAdminAccess(status) {
  const setupRequired = status.setupRequired;
  const setupEnabled = status.setupEnabled !== false;
  document.querySelector("#admin-access").hidden = false;
  document.querySelector("#admin-dashboard").hidden = true;
  document.querySelector("#admin-setup-form").hidden = !setupRequired || !setupEnabled;
  document.querySelector("#admin-login-form").hidden = setupRequired;
  document.querySelector("#admin-setup-token-field").hidden = !status.setupTokenRequired;
  document.querySelector("#admin-setup-token").required = status.setupTokenRequired && setupEnabled;
  document.querySelector("#admin-login-password").minLength = status.setupTokenRequired ? 12 : 1;
  document.querySelector("#admin-access-title").textContent = setupRequired
    ? "Create the administrator account"
    : "Administrator access";
  document.querySelector("#admin-access-description").textContent = setupRequired
    ? setupEnabled
      ? "Set a strong password for the one-time administrator account."
      : "Remote admin setup is not configured. Set XENITH_ADMIN_SETUP_TOKEN on the backend first."
    : "Enter the administrator password to view registered customers.";
}

async function loadAdminPage() {
  try {
    const status = await apiRequest("/api/admin/status");
    if (status.setupRequired) {
      showAdminAccess(status);
      return;
    }
    try {
      const result = await apiRequest("/api/admin/customers");
      document.querySelector("#admin-access").hidden = true;
      document.querySelector("#admin-dashboard").hidden = false;
      adminCustomers = result.customers;
      renderAdminCustomers();
    } catch (error) {
      if (error.status === 401) {
        showAdminAccess({ setupRequired: false, setupTokenRequired: false, setupEnabled: true });
      } else {
        throw error;
      }
    }
  } catch (error) {
    showAdminAccess({ setupRequired: false, setupTokenRequired: false, setupEnabled: true });
    document.querySelector("#admin-access-description").textContent = error.message;
  }
}

function renderAdminCustomers() {
  const body = document.querySelector("#admin-customers");
  body.replaceChildren();
  adminCustomers.forEach((customer) => {
    const row = document.createElement("tr");
    [
      customer.name,
      customer.email || "Not provided",
      customer.phone || "Not provided",
      formatAdminDate(customer.dateOfBirth, true),
      customer.accountNumber,
      formatMoney(customer.balanceCents),
      formatAdminDate(customer.createdAt),
    ].forEach((value) => {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    });
    const actionCell = document.createElement("td");
    const button = document.createElement("button");
    button.className = "admin-view-button";
    button.type = "button";
    button.textContent = "Transactions";
    button.addEventListener("click", () => selectAdminCustomer(customer));
    actionCell.append(button);
    row.append(actionCell);
    body.append(row);
  });
  document.querySelector("#admin-empty").hidden = adminCustomers.length > 0;
}

function selectAdminCustomer(customer) {
  selectedAdminCustomer = customer;
  document.querySelector("#admin-customer-detail").hidden = false;
  document.querySelector("#admin-customer-name").textContent = customer.name;
  document.querySelector("#admin-customer-account").textContent =
    `Account ${customer.accountNumber} · ${customer.email || customer.phone || "No contact details"}`;
  document.querySelector("#admin-customer-pin-form").reset();
  resetPinVisibility(document.querySelector("#admin-customer-pin-form"));
  document.querySelector("#admin-customer-pin-error").hidden = true;
  document.querySelector("#admin-transaction-results").hidden = true;
  document.querySelector("#admin-customer-pin").focus();
  document.querySelector("#admin-customer-detail").scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderAdminTransactions(transactions) {
  const body = document.querySelector("#admin-transactions");
  body.replaceChildren();
  transactions.forEach((transaction) => {
    const row = document.createElement("tr");
    [
      transaction.type === "deposit" ? "Money in" : "Money out",
      `${transaction.name}${transaction.note ? ` · ${transaction.note}` : ""}`,
      formatAdminDate(transaction.date),
      transaction.reference || "—",
      `${transaction.type === "deposit" ? "+" : "−"}${formatMoney(transaction.cents)}`,
    ].forEach((value) => {
      const cell = document.createElement("td");
      cell.textContent = value;
      row.append(cell);
    });
    body.append(row);
  });
  document.querySelector("#admin-transactions-empty").hidden = transactions.length > 0;
  document.querySelector("#admin-transaction-results").hidden = false;
}

async function submitAdminAuthentication(event, isSetup) {
  event.preventDefault();
  const form = event.currentTarget;
  const error = document.querySelector(isSetup ? "#admin-setup-error" : "#admin-login-error");
  const passwordInput = document.querySelector(isSetup ? "#admin-setup-password" : "#admin-login-password");
  const password = passwordInput.value;
  error.hidden = true;
  if (isSetup && password !== document.querySelector("#admin-setup-confirm").value) {
    error.textContent = "The admin passwords do not match.";
    error.hidden = false;
    document.querySelector("#admin-setup-confirm").focus();
    return;
  }
  const submitButton = form.querySelector('button[type="submit"]');
  submitButton.disabled = true;
  try {
    const body = { password };
    if (isSetup) body.setupToken = document.querySelector("#admin-setup-token").value || null;
    await apiRequest(isSetup ? "/api/admin/setup" : "/api/admin/login", {
      method: "POST",
      body,
    });
    form.reset();
    await loadAdminPage();
  } catch (authError) {
    error.textContent = authError.message;
    error.hidden = false;
    if (isSetup && authError.status === 409) await loadAdminPage();
  } finally {
    submitButton.disabled = false;
  }
}

function setAuthMode(mode) {
  resetPinVisibility(profileForm);
  authMode = mode;
  const register = mode === "register";
  const setupPin = mode === "setup-pin";
  const showConfirmation = register || setupPin;
  const identifierInput = document.querySelector("#profile-identifier-input");
  const registrationEmail = document.querySelector("#registration-email-input");
  const registrationPhone = document.querySelector("#registration-phone-input");
  const dateOfBirthInput = document.querySelector("#profile-dob-input");
  const today = new Date();
  dateOfBirthInput.max = [
    today.getFullYear(),
    String(today.getMonth() + 1).padStart(2, "0"),
    String(today.getDate()).padStart(2, "0"),
  ].join("-");
  if (mode === "login" && rememberedIdentifier && !identifierInput.value) {
    identifierInput.value = rememberedIdentifier;
  }
  const identifierLocked = mode === "login"
    && Boolean(rememberedIdentifier)
    && identifierInput.value === rememberedIdentifier;
  document.querySelector("#profile-name-field").hidden = !register;
  document.querySelector("#registration-contact-fields").hidden = !register;
  document.querySelector("#login-identifier-field").hidden = register;
  document.querySelector("#profile-name-input").required = register;
  registrationEmail.required = register;
  registrationPhone.required = register;
  dateOfBirthInput.required = register;
  identifierInput.required = !register;
  document.querySelector("#account-pin-confirm-field").hidden = !showConfirmation;
  document.querySelector("#account-pin-confirm-input").required = showConfirmation;
  document.querySelector("#account-pin-label").textContent = register || setupPin
    ? "Create a 6-digit account PIN"
    : "Account PIN";
  document.querySelector("#account-pin-input").autocomplete = register || setupPin
    ? "new-password"
    : "current-password";
  document.querySelector("#account-pin-input").placeholder = register || setupPin
    ? "6 digits"
    : "Enter your PIN";
  document.querySelector("#change-login-identifier").hidden = !identifierLocked;
  identifierInput.readOnly = identifierLocked;
  identifierInput.autocomplete = identifierInput.value.includes("@") ? "email" : "tel";
  document.querySelector("#profile-returning").hidden = register;
  document.querySelector("#profile-returning").textContent = setupPin
    ? "This older saved profile has no account PIN yet. Create one now to keep using it."
    : "Enter the PIN for your saved account. Your name and account number remain linked to this email or phone.";
  document.querySelector("#register-mode").setAttribute("aria-selected", String(register));
  document.querySelector("#login-mode").setAttribute("aria-selected", String(mode === "login"));
  document.querySelector("#enter-preview").innerHTML = register
    ? "Create preview account <span>→</span>"
    : setupPin
      ? "Save PIN and open account <span>→</span>"
      : "Open my account <span>→</span>";
  document.querySelector("#profile-error").hidden = true;
}

function setTheme(theme, persist) {
  document.documentElement.dataset.theme = theme;
  const dark = theme === "dark";
  document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
    button.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
    const glyph = button.querySelector(".theme-glyph");
    const label = button.querySelector(".theme-label");
    if (glyph) glyph.textContent = dark ? "☀" : "☾";
    if (label) label.textContent = dark ? "Light mode" : "Dark mode";
  });
  document.querySelector('meta[name="theme-color"]').content = dark ? "#0e1927" : "#f3f7fa";
  if (persist) {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch (error) {
      console.error("Could not save Xenith theme preference.", error);
      showToast("Theme changed, but this browser could not save the preference.");
    }
  }
}

function loadTheme() {
  try {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    setTheme(saved === "dark" ? "dark" : "light", false);
  } catch (error) {
    console.error("Could not load Xenith theme preference.", error);
    setTheme("light", false);
  }
}

function initials(name) {
  return name
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => part.charAt(0).toUpperCase())
    .join("");
}

function updateProfileDetails() {
  if (!currentProfile) return;
  const firstName = currentProfile.name.trim().split(/\s+/)[0];
  const identifier = currentProfile.identifier;
  document.querySelector("#welcome-name").textContent = firstName;
  document.querySelector("#active-profile-name").textContent = currentProfile.name;
  document.querySelector("#active-profile-account-number").textContent = currentProfile.accountNumber;
  document.querySelector("#active-profile-identifier").textContent = identifier;
  document.querySelector("#sidebar-initials").textContent = initials(currentProfile.name);
  document.querySelector("#header-initials").textContent = initials(currentProfile.name);
  document.querySelector("#profile-page-initials").textContent = initials(currentProfile.name);
  document.querySelector("#account-profile-name").textContent = currentProfile.name;
  document.querySelector("#account-profile-email").textContent = currentProfile.email || "Not provided";
  document.querySelector("#account-profile-phone").textContent = currentProfile.phone || "Not provided";
  document.querySelector("#account-profile-dob").textContent = currentProfile.dateOfBirth
    ? new Intl.DateTimeFormat("en-NG", { day: "numeric", month: "long", year: "numeric" })
      .format(new Date(`${currentProfile.dateOfBirth}T12:00:00`))
    : "Not provided";
  document.querySelector("#account-profile-number").textContent = currentProfile.accountNumber;
  document.querySelector("#account-profile-age").textContent = currentProfile.age === null
    ? "Not added"
    : `${currentProfile.age} years`;
  const hasPhoto = Boolean(currentProfile.avatarData);
  [
    ["#sidebar-avatar-image", "#sidebar-initials"],
    ["#header-avatar-image", "#header-initials"],
    ["#profile-page-avatar-image", "#profile-page-initials"],
  ].forEach(([imageSelector, initialsSelector]) => {
    const image = document.querySelector(imageSelector);
    const fallback = document.querySelector(initialsSelector);
    image.hidden = !hasPhoto;
    fallback.hidden = hasPhoto;
    if (hasPhoto) image.src = currentProfile.avatarData;
    else image.removeAttribute("src");
  });
  document.querySelector("#remove-profile-photo").hidden = !hasPhoto;
  document.querySelector("#account-number").textContent = currentProfile.accountNumber;
  document.querySelector("#pin-status").textContent = currentProfile.hasTransferPin
    ? "Change transfer PIN"
    : "Set a transfer PIN";
}

function updateBalances() {
  if (!currentProfile) return;
  const display = balanceHidden ? "₦ ••••••" : formatMoney(currentProfile.balanceCents);
  document.querySelector("#balance").textContent = display;
  document.querySelector("#account-balance").textContent = balanceHidden ? "••••••" : formatMoney(currentProfile.balanceCents);
  document.querySelector("#available-balance").textContent = balanceHidden ? "••••••" : formatMoney(currentProfile.balanceCents);
  const visibilityButton = document.querySelector("#hide-balance");
  visibilityButton.setAttribute("aria-label", balanceHidden ? "Show balance" : "Hide balance");
  visibilityButton.setAttribute("aria-pressed", String(balanceHidden));
}

function renderTransactions() {
  if (!currentProfile) return;
  const body = document.querySelector("#transactions");
  const empty = document.querySelector("#empty-state");
  const table = document.querySelector("#table-wrap");
  const query = document.querySelector("#search").value.trim().toLocaleLowerCase();
  const filter = document.querySelector("#filter").value;
  const visible = currentProfile.transactions
    .filter((item) => {
      const direction = item.type === "deposit" ? "in" : "out";
      if (filter !== "all" && direction !== filter) return false;
      return `${item.name} ${item.note}`.toLocaleLowerCase().includes(query);
    })
    .sort((a, b) => Date.parse(b.date) - Date.parse(a.date));

  body.replaceChildren();
  visible.forEach((item) => {
    const isDeposit = item.type === "deposit";
    const row = document.createElement("tr");
    const transactionCell = document.createElement("td");
    const label = document.createElement("div");
    const icon = document.createElement("i");
    const info = document.createElement("span");
    const name = document.createElement("b");
    const note = document.createElement("small");
    const dateCell = document.createElement("td");
    const accountCell = document.createElement("td");
    const statusCell = document.createElement("td");
    const status = document.createElement("span");
    const amountCell = document.createElement("td");

    label.className = "transaction-label";
    icon.className = `transaction-icon${isDeposit ? "" : " out"}`;
    icon.textContent = isDeposit ? "＋" : "↗";
    info.className = "transaction-info";
    name.textContent = item.name;
    note.textContent = item.note || (isDeposit ? "Preview deposit" : "Preview transfer");
    info.append(name, note);
    label.append(icon, info);
    transactionCell.append(label);
    dateCell.textContent = new Intl.DateTimeFormat("en-NG", {
      month: "short",
      day: "numeric",
      year: "numeric",
    }).format(new Date(item.date));
    accountCell.textContent = `••${currentProfile.accountNumber.slice(-4)}`;
    status.className = "transaction-status";
    status.textContent = "Simulated";
    statusCell.append(status);
    amountCell.className = `transaction-amount${isDeposit ? "" : " out"}`;
    amountCell.textContent = `${isDeposit ? "+" : "−"}${formatMoney(item.cents)}`;
    if (item.reference) {
      const receiptButton = document.createElement("button");
      receiptButton.className = "receipt-link";
      receiptButton.type = "button";
      receiptButton.textContent = "View receipt";
      receiptButton.addEventListener("click", () => openSavedReceipt(item.reference));
      info.append(receiptButton);
    }
    row.append(transactionCell, dateCell, accountCell, statusCell, amountCell);
    body.append(row);
  });

  table.hidden = visible.length === 0;
  empty.hidden = visible.length > 0;
  if (currentProfile.transactions.length > 0 && visible.length === 0) {
    empty.querySelector("b").textContent = "No matching activity";
    empty.querySelector("p").textContent = "Try another search or activity filter.";
  } else {
    empty.querySelector("b").textContent = "No transactions yet";
    empty.querySelector("p").textContent = "Your balance starts at ₦2,000,000.00. Activity appears here when you add preview funds or make a simulated transfer.";
  }
}

function renderActivityChart() {
  if (!currentProfile) return;
  const chart = document.querySelector("#activity-chart");
  const now = new Date();
  const months = [];
  for (let offset = 5; offset >= 0; offset -= 1) {
    months.push(new Date(now.getFullYear(), now.getMonth() - offset, 1));
  }
  const monthly = new Map(months.map((month) => [
    `${month.getFullYear()}-${month.getMonth()}`,
    { deposits: 0, transfers: 0 },
  ]));
  currentProfile.transactions.forEach((transaction) => {
    const date = new Date(transaction.date);
    const totals = monthly.get(`${date.getFullYear()}-${date.getMonth()}`);
    if (totals) totals[transaction.type === "deposit" ? "deposits" : "transfers"] += transaction.cents;
  });
  const highest = Math.max(0, ...Array.from(monthly.values()).flatMap((values) => [values.deposits, values.transfers]));
  chart.replaceChildren();
  months.forEach((month) => {
    const totals = monthly.get(`${month.getFullYear()}-${month.getMonth()}`);
    const group = document.createElement("div");
    const bars = document.createElement("div");
    const label = document.createElement("span");
    const labelText = new Intl.DateTimeFormat("en-NG", { month: "short" }).format(month);
    group.className = "chart-month";
    group.setAttribute(
      "aria-label",
      `${labelText}: deposits ${formatMoney(totals.deposits)}, transfers ${formatMoney(totals.transfers)}`,
    );
    bars.className = "chart-bars";
    [
      ["deposit-bar", totals.deposits],
      ["transfer-bar", totals.transfers],
    ].forEach(([className, value]) => {
      const bar = document.createElement("span");
      bar.className = className;
      bar.title = formatMoney(value);
      bar.style.height = highest === 0 || value === 0 ? "0%" : `${Math.max(4, value / highest * 100)}%`;
      bars.append(bar);
    });
    label.textContent = labelText;
    bars.append(label);
    group.append(bars);
    chart.append(group);
  });
}

function renderDashboard() {
  const now = new Date();
  document.querySelector("#today").textContent = new Intl.DateTimeFormat("en-NG", {
    weekday: "short",
    month: "short",
    day: "numeric",
  }).format(now);
  document.querySelector("#today-long").textContent = new Intl.DateTimeFormat("en-NG", {
    weekday: "long",
    month: "long",
    day: "numeric",
    year: "numeric",
  }).format(now).toUpperCase();
  updateProfileDetails();
  updateBalances();
  renderTransactions();
  renderActivityChart();
}

function storeRememberedIdentifier(identifier) {
  rememberedIdentifier = identifier;
  try {
    window.localStorage.setItem(LAST_PROFILE_IDENTIFIER_KEY, identifier);
  } catch (error) {
    console.error("Could not remember the last Xenith account identifier.", error);
    showToast("Your account opened, but this browser could not remember its identifier.");
  }
}

async function openAccountPage() {
  if (!currentProfile && window.location.protocol !== "file:") {
    try {
      const result = await apiRequest("/api/me");
      if (result.profile) {
        currentProfile = result.profile;
        currentIdentifier = currentProfile.identifier;
        storeRememberedIdentifier(currentIdentifier);
      }
    } catch (error) {
      if (error.status !== 401) showToast(error.message);
    }
  }
  if (!currentProfile) {
    setAuthMode("login");
    showScreen("login");
    document.querySelector(rememberedIdentifier ? "#account-pin-input" : "#profile-identifier-input").focus();
    return;
  }
  showScreen("dashboard");
  document.querySelector("#overview").hidden = true;
  document.querySelector("#account-page").hidden = false;
  document.querySelector("#page-title").textContent = "My account";
  window.scrollTo({ top: 0, behavior: "smooth" });
}

async function restoreSession() {
  if (window.location.protocol === "file:") {
    const warning = document.querySelector("#backend-warning");
    warning.hidden = false;
    document.querySelector("#backend-warning-text").textContent =
      "Open Start Xenith.bat in this folder to start the account service and open the website.";
    return;
  }
  try {
    const result = await apiRequest("/api/me");
    if (result.profile) {
      currentProfile = result.profile;
      currentIdentifier = currentProfile.identifier;
      storeRememberedIdentifier(currentIdentifier);
      renderDashboard();
    }
  } catch (error) {
    if (error.status === 0) {
      const warning = document.querySelector("#backend-warning");
      warning.hidden = false;
      document.querySelector("#backend-warning-text").textContent =
        "Xenith could not connect to its account service. Close this tab and open Start Xenith.bat in the project folder.";
    } else if (error.status !== 401) {
      showToast(error.message);
    }
  }
}

function openPinDialog() {
  if (!currentProfile) return;
  const isChanging = currentProfile.hasTransferPin;
  const pinForm = document.querySelector("#pin-form");
  pinForm.reset();
  resetPinVisibility(pinForm);
  document.querySelector("#pin-error").hidden = true;
  document.querySelector("#pin-title").textContent = isChanging ? "Change your transfer PIN" : "Set a transfer PIN";
  document.querySelector("#pin-description").textContent = isChanging
    ? "Enter your current demo PIN, then choose a new 6-digit PIN."
    : "Create a 6-digit PIN for simulated transfers.";
  document.querySelector("#current-pin-wrap").hidden = !isChanging;
  document.querySelector("#save-pin").textContent = isChanging ? "Update demo PIN" : "Save demo PIN";
  document.querySelector("#pin-dialog").showModal();
  window.setTimeout(() => document.querySelector(isChanging ? "#current-pin" : "#new-pin").focus(), 0);
}

async function updateRecipientLookup() {
  const accountInput = document.querySelector("#recipient-account");
  const status = document.querySelector("#recipient-lookup");
  const summary = document.querySelector("#recipient-summary");
  accountInput.value = accountInput.value.replace(/\D/g, "").slice(0, 10);
  summary.hidden = true;
  status.className = "lookup-status";
  const accountNumber = accountInput.value;
  const requestId = ++lookupRequest;
  if (accountNumber.length < 10) {
    status.textContent = "Enter a 10-digit Xenith preview account number.";
    return null;
  }
  if (currentProfile && accountNumber === currentProfile.accountNumber) {
    status.classList.add("error");
    status.textContent = "This is your own account. Enter another account number.";
    return null;
  }

  status.textContent = "Looking up account...";
  try {
    const recipient = await apiRequest(`/api/recipients/${encodeURIComponent(accountNumber)}`);
    if (requestId !== lookupRequest || accountInput.value !== accountNumber) return null;
    document.querySelector("#resolved-recipient").textContent = recipient.name;
    document.querySelector("#resolved-bank").textContent = `${recipient.bankName} preview`;
    summary.hidden = false;
    status.classList.add("success");
    status.textContent = "Account found in the Xenith preview directory.";
    return recipient;
  } catch (error) {
    if (requestId !== lookupRequest || accountInput.value !== accountNumber) return null;
    status.classList.add("error");
    status.textContent = error.status === 404
      ? "No account matches that number in the Xenith preview directory."
      : error.message;
    return null;
  }
}

function openAction(type) {
  if (!currentProfile) {
    setAuthMode("login");
    showScreen("login");
    return;
  }
  if (type === "transfer" && !currentProfile.hasTransferPin) {
    showToast("Set a transfer PIN before trying a simulated transfer.");
    openPinDialog();
    return;
  }
  actionType = type;
  pendingAction = null;
  actionForm.reset();
  document.querySelector("#form-error").hidden = true;
  document.querySelector("#transfer-pin-error").hidden = true;
  document.querySelector("#recipient-lookup").textContent = "Enter a 10-digit Xenith preview account number.";
  document.querySelector("#recipient-lookup").className = "lookup-status";
  document.querySelector("#recipient-summary").hidden = true;
  const isTransfer = type === "transfer";
  document.querySelector("#action-icon").textContent = isTransfer ? "↗" : "＋";
  document.querySelector("#action-label").textContent = isTransfer ? "PREVIEW TRANSFER" : "PREVIEW DEPOSIT";
  document.querySelector("#action-title").textContent = isTransfer ? "Transfer to an account" : "Deposit preview funds";
  document.querySelector("#action-description").textContent = isTransfer
    ? "Enter an account number to look up another Xenith preview profile."
    : "Add simulated test funds to this account. This is not a real deposit.";
  document.querySelector("#recipient-wrap").hidden = !isTransfer;
  document.querySelector("#note-wrap").hidden = !isTransfer;
  const amountInput = document.querySelector("#amount");
  document.querySelector("#amount-limit").hidden = !isTransfer;
  if (isTransfer) {
    document.querySelector("#transfer-available").textContent = formatMoney(currentProfile.balanceCents);
    if (currentProfile.balanceCents > 0) amountInput.max = (currentProfile.balanceCents / 100).toFixed(2);
    else amountInput.removeAttribute("max");
  } else {
    amountInput.removeAttribute("max");
  }
  actionDialog.showModal();
  window.setTimeout(() => document.querySelector(isTransfer ? "#recipient-account" : "#amount").focus(), 0);
}

function closeDialogs() {
  if (actionDialog.open) actionDialog.close();
  if (reviewDialog.open) reviewDialog.close();
  const pinDialog = document.querySelector("#pin-dialog");
  if (pinDialog.open) pinDialog.close();
  pendingAction = null;
}

function reviewAction(action) {
  pendingAction = action;
  const isTransfer = action.type === "transfer";
  document.querySelector("#review-title").textContent = isTransfer ? "Review this transfer" : "Review this deposit";
  document.querySelector("#review-description").textContent = isTransfer
    ? "Review the matched preview recipient before confirming. Nothing is sent to a real bank."
    : "This simulated deposit only updates your preview account.";
  document.querySelector("#review-recipient-line").hidden = !isTransfer;
  document.querySelector("#review-recipient").textContent = action.recipient || "";
  document.querySelector("#review-bank-line").hidden = !isTransfer;
  document.querySelector("#review-bank").textContent = action.bankName || "";
  document.querySelector("#review-account-line").hidden = !isTransfer;
  document.querySelector("#review-account").textContent = action.recipientAccount || "";
  document.querySelector("#review-amount").textContent = formatMoney(action.cents);
  document.querySelector("#review-note-line").hidden = !action.note;
  document.querySelector("#review-note").textContent = action.note || "";
  document.querySelector("#review-pin-wrap").hidden = !isTransfer;
  document.querySelector("#transfer-pin").value = "";
  document.querySelector("#transfer-pin-error").hidden = true;
  resetPinVisibility(reviewDialog);
  document.querySelector("#confirm-action").textContent = isTransfer ? "Confirm preview transfer" : "Confirm preview deposit";
  actionDialog.close();
  reviewDialog.showModal();
  document.querySelector("#confirm-action").focus();
}

async function confirmAction() {
  if (!pendingAction || !currentProfile) return;
  const action = pendingAction;
  const confirmButton = document.querySelector("#confirm-action");
  const pinError = document.querySelector("#transfer-pin-error");
  confirmButton.disabled = true;
  try {
    const body = action.type === "transfer"
      ? {
        accountNumber: action.recipientAccount,
        amountCents: action.cents,
        note: action.note,
        pin: document.querySelector("#transfer-pin").value,
      }
      : { amountCents: action.cents, note: "Simulated deposit" };
    const result = await apiRequest(
      action.type === "transfer" ? "/api/actions/transfer" : "/api/actions/deposit",
      { method: "POST", body },
    );
    if (action.type === "transfer" && !result.receipt) {
      throw new ApiError("Transfer completed, but its receipt could not be loaded. Check recent activity to reopen it.", 500);
    }
    currentProfile = result.profile;
    currentIdentifier = currentProfile.identifier;
    pendingAction = null;
    closeDialogs();
    renderDashboard();
    if (action.type === "transfer") {
      showTransferReceipt(result.receipt);
    } else {
      showToast(`${formatMoney(action.cents)} added to the preview. No money was deposited.`);
    }
  } catch (error) {
    if (action.type === "transfer" && error.status === 401 && error.message === "Transfer PIN is incorrect.") {
      pinError.textContent = error.message;
      pinError.hidden = false;
      document.querySelector("#transfer-pin").value = "";
      document.querySelector("#transfer-pin").focus();
    } else {
      showToast(error.message);
    }
  } finally {
    confirmButton.disabled = false;
  }
}

async function finishAuthentication(result, welcomeMessage) {
  currentProfile = result.profile;
  currentIdentifier = currentProfile.identifier;
  storeRememberedIdentifier(currentIdentifier);
  balanceHidden = false;
  setAuthMode("login");
  showScreen("dashboard");
  showToast(welcomeMessage);
}

async function submitProfileForm(event) {
  event.preventDefault();
  const formError = document.querySelector("#profile-error");
  const submitButton = document.querySelector("#enter-preview");
  const name = document.querySelector("#profile-name-input").value.trim();
  const identifier = authMode === "register"
    ? normalizeProfileIdentifier(document.querySelector("#registration-email-input").value)
    : normalizeProfileIdentifier(document.querySelector("#profile-identifier-input").value);
  const phone = normalizeProfileIdentifier(document.querySelector("#registration-phone-input").value);
  const dateOfBirth = document.querySelector("#profile-dob-input").value;
  const pin = document.querySelector("#account-pin-input").value;
  const confirmation = document.querySelector("#account-pin-confirm-input").value;
  const showError = (message, selector) => {
    formError.textContent = message;
    formError.hidden = false;
    if (selector) document.querySelector(selector).focus();
  };
  formError.hidden = true;

  if (authMode === "register" && !isEmailIdentifier(identifier)) {
    showError("Enter a valid email address.", "#registration-email-input");
    return;
  }
  if (authMode === "register" && !isPhoneIdentifier(phone)) {
    showError("Enter a valid international phone number, such as +2348012345678.", "#registration-phone-input");
    return;
  }
  if (authMode !== "register" && !isEmailIdentifier(identifier) && !isPhoneIdentifier(identifier)) {
    showError("Enter a valid email address or international phone number, such as +2348012345678.", "#profile-identifier-input");
    return;
  }
  if (!/^\d{6}$/.test(pin)) {
    showError("Enter a PIN with exactly 6 digits.", "#account-pin-input");
    return;
  }
  if ((authMode === "register" || authMode === "setup-pin") && pin !== confirmation) {
    showError("The account PINs do not match.", "#account-pin-confirm-input");
    return;
  }
  if (authMode === "register") {
    if (name.length < 2 || name.length > 60) {
      showError("Enter a name between 2 and 60 characters.", "#profile-name-input");
      return;
    }
    const dob = /^\d{4}-\d{2}-\d{2}$/.test(dateOfBirth)
      ? new Date(`${dateOfBirth}T00:00:00`)
      : null;
    const today = new Date();
    const birthdayHasPassed = dob
      && (today.getMonth() > dob.getMonth()
        || (today.getMonth() === dob.getMonth() && today.getDate() >= dob.getDate()));
    const age = dob
      ? today.getFullYear() - dob.getFullYear()
        - (birthdayHasPassed ? 0 : 1)
      : -1;
    const validDate = dob
      && !Number.isNaN(dob.getTime())
      && dob.getFullYear() === Number(dateOfBirth.slice(0, 4))
      && dob.getMonth() + 1 === Number(dateOfBirth.slice(5, 7))
      && dob.getDate() === Number(dateOfBirth.slice(8, 10))
      && dob <= new Date(`${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}T00:00:00`)
      && age <= 120;
    if (!validDate) {
      showError("Enter a valid date of birth no more than 120 years ago.", "#profile-dob-input");
      return;
    }
  }

  submitButton.disabled = true;
  try {
    let result;
    if (authMode === "register") {
      result = await apiRequest("/api/auth/register", {
        method: "POST",
        body: { name, email: identifier, phone, dateOfBirth, pin },
      });
      await finishAuthentication(result, `Preview profile created for ${result.profile.name}. Balance starts at ₦0.00.`);
    } else if (authMode === "setup-pin") {
      result = await apiRequest("/api/auth/setup-pin", {
        method: "POST",
        body: { identifier, pin },
      });
      await finishAuthentication(result, `PIN saved. Welcome to your account, ${result.profile.name}.`);
    } else {
      result = await apiRequest("/api/auth/login", {
        method: "POST",
        body: { identifier, pin },
      });
      await finishAuthentication(result, `Welcome back, ${result.profile.name}. Your account number is unchanged.`);
    }
  } catch (error) {
    if (authMode === "login" && error.status === 409 && error.message.includes("one-time PIN setup")) {
      setAuthMode("setup-pin");
      showError("This imported profile needs a PIN. Choose a new six-digit PIN to continue.", "#account-pin-input");
    } else {
      if (authMode === "register" && error.status === 409) setAuthMode("login");
      showError(error.message, error.status === 422 ? "#profile-identifier-input" : null);
    }
  } finally {
    submitButton.disabled = false;
  }
}

async function saveProfilePhoto(file) {
  const error = document.querySelector("#profile-photo-error");
  error.hidden = true;
  if (!currentProfile || !file) return;
  if (!/^image\/(?:jpeg|png|webp|gif)$/.test(file.type) || file.size > 8_000_000) {
    error.textContent = "Choose a JPG, PNG, GIF or WebP image smaller than 8 MB.";
    error.hidden = false;
    return;
  }

  try {
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.addEventListener("load", () => resolve(reader.result));
      reader.addEventListener("error", () => reject(new Error("The selected image could not be read.")));
      reader.readAsDataURL(file);
    });
    const image = await new Promise((resolve, reject) => {
      const loadedImage = new Image();
      loadedImage.addEventListener("load", () => resolve(loadedImage));
      loadedImage.addEventListener("error", () => reject(new Error("The selected file is not a readable image.")));
      loadedImage.src = dataUrl;
    });
    const canvas = document.createElement("canvas");
    const scale = Math.min(1, 256 / Math.max(image.naturalWidth, image.naturalHeight));
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale));
    const context = canvas.getContext("2d");
    if (!context) throw new Error("Image processing is unavailable in this browser.");
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    const avatarData = canvas.toDataURL("image/jpeg", 0.82);
    if (avatarData.length > 350_000) throw new Error("The resized image is too large to save.");
    const result = await apiRequest("/api/profile/photo", {
      method: "PUT",
      body: { avatarData },
    });
    currentProfile = result.profile;
    updateProfileDetails();
    showToast("Your profile photo was saved with your account.");
  } catch (photoError) {
    console.error("Could not save the Xenith profile photo.", photoError);
    error.textContent = photoError.message || "This image could not be processed or saved. Try another image.";
    error.hidden = false;
  }
}

async function importLegacyProfiles(file) {
  if (!file) return;
  try {
    const text = await file.text();
    const backup = JSON.parse(text);
    const result = await apiRequest("/api/migrate-legacy", {
      method: "POST",
      body: backup,
    });
    if (result.lastIdentifier) {
      document.querySelector("#profile-identifier-input").value = result.lastIdentifier;
      storeRememberedIdentifier(result.lastIdentifier);
    }
    profileForm.reset();
    setAuthMode("login");
    showToast(`${result.imported} old profile${result.imported === 1 ? "" : "s"} imported. Sign in with your saved PIN.`);
  } catch (error) {
    showToast(error.message || "The profile backup could not be imported.");
  }
}

document.querySelectorAll("[data-screen]").forEach((button) => {
  button.addEventListener("click", () => {
    const target = button.dataset.screen;
    if (button.dataset.authMode) setAuthMode(button.dataset.authMode);
    if (screens[target]) showScreen(target);
  });
});

document.querySelector("#register-mode").addEventListener("click", () => setAuthMode("register"));
document.querySelector("#login-mode").addEventListener("click", () => setAuthMode("login"));
profileForm.addEventListener("submit", submitProfileForm);
document.querySelector("#profile-identifier-input").addEventListener("input", () => {
  document.querySelector("#account-pin-input").value = "";
  document.querySelector("#account-pin-confirm-input").value = "";
  document.querySelector("#profile-error").hidden = true;
  const identifier = document.querySelector("#profile-identifier-input");
  identifier.readOnly = false;
  document.querySelector("#change-login-identifier").hidden = true;
});
document.querySelector("#change-login-identifier").addEventListener("click", () => {
  rememberedIdentifier = null;
  const identifierInput = document.querySelector("#profile-identifier-input");
  identifierInput.readOnly = false;
  identifierInput.value = "";
  document.querySelector("#account-pin-input").value = "";
  document.querySelector("#account-pin-confirm-input").value = "";
  document.querySelector("#change-login-identifier").hidden = true;
  identifierInput.focus();
});
document.querySelector("#home-account-button").addEventListener("click", openAccountPage);
document.querySelector("#header-account-button").addEventListener("click", openAccountPage);
document.querySelector("#account-back").addEventListener("click", () => showScreen("dashboard"));
document.querySelector("#profile-photo-input").addEventListener("change", (event) => {
  saveProfilePhoto(event.currentTarget.files[0]);
  event.currentTarget.value = "";
});
document.querySelector("#remove-profile-photo").addEventListener("click", async () => {
  if (!currentProfile || !currentProfile.avatarData) return;
  const error = document.querySelector("#profile-photo-error");
  error.hidden = true;
  try {
    const result = await apiRequest("/api/profile/photo", {
      method: "PUT",
      body: { avatarData: null },
    });
    currentProfile = result.profile;
    updateProfileDetails();
    showToast("Your profile photo was removed.");
  } catch (photoError) {
    error.textContent = photoError.message;
    error.hidden = false;
  }
});
document.querySelector("#exit-preview").addEventListener("click", async () => {
  try {
    await apiRequest("/api/auth/logout", { method: "POST" });
    currentProfile = null;
    currentIdentifier = null;
    rememberedIdentifier = null;
    try {
      window.localStorage.removeItem(LAST_PROFILE_IDENTIFIER_KEY);
    } catch (error) {
      console.error("Could not clear the remembered account identifier.", error);
    }
    profileForm.reset();
    setAuthMode("login");
    showScreen("login");
    document.querySelector("#profile-identifier-input").focus();
  } catch (error) {
    showToast(error.message);
  }
});
document.querySelector("#hide-balance").addEventListener("click", () => {
  balanceHidden = !balanceHidden;
  updateBalances();
});
document.querySelectorAll("[data-action]").forEach((button) => {
  button.addEventListener("click", () => openAction(button.dataset.action));
});
document.querySelector("#add-funds").addEventListener("click", () => openAction("deposit"));
document.querySelector("#send-funds").addEventListener("click", () => openAction("transfer"));

actionForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = document.querySelector("#form-error");
  const cents = amountToCents(document.querySelector("#amount").value);
  const recipientAccount = document.querySelector("#recipient-account").value.trim();
  const note = document.querySelector("#note").value.trim();
  let recipient = null;
  if (actionType === "transfer") {
    recipient = await updateRecipientLookup();
    if (!recipient) {
      error.textContent = "Enter an account number that matches another Xenith preview profile.";
      error.hidden = false;
      document.querySelector("#recipient-account").focus();
      return;
    }
  }
  if (cents === null || cents > MAX_BALANCE_CENTS) {
    error.textContent = "Enter an amount above ₦0.00, with no more than 2 decimal places.";
    error.hidden = false;
    document.querySelector("#amount").focus();
    return;
  }
  if (actionType === "transfer" && cents > currentProfile.balanceCents) {
    error.textContent = `That is more than your available preview balance of ${formatMoney(currentProfile.balanceCents)}.`;
    error.hidden = false;
    document.querySelector("#amount").focus();
    return;
  }
  error.hidden = true;
  reviewAction({
    type: actionType,
    cents,
    recipient: recipient ? recipient.name : "",
    recipientAccount,
    bankName: recipient ? `${recipient.bankName} preview` : "",
    note,
  });
});

document.querySelector("#close-action").addEventListener("click", closeDialogs);
document.querySelector("#close-review").addEventListener("click", closeDialogs);
document.querySelector("#close-receipt").addEventListener("click", () => document.querySelector("#receipt-dialog").close());
document.querySelector("#close-receipt-action").addEventListener("click", () => document.querySelector("#receipt-dialog").close());
document.querySelector("#print-receipt").addEventListener("click", () => window.print());
document.querySelector("#close-pin").addEventListener("click", () => document.querySelector("#pin-dialog").close());
document.querySelector("#go-back").addEventListener("click", () => {
  reviewDialog.close();
  actionDialog.showModal();
});
document.querySelector("#confirm-action").addEventListener("click", confirmAction);
document.querySelector("#recipient-account").addEventListener("input", () => {
  document.querySelector("#form-error").hidden = true;
  updateRecipientLookup();
});
document.querySelector("#amount").addEventListener("input", () => {
  if (actionType !== "transfer" || !currentProfile) return;
  const error = document.querySelector("#form-error");
  const cents = amountToCents(document.querySelector("#amount").value);
  if (cents !== null && cents > currentProfile.balanceCents) {
    error.textContent = `That is more than your available preview balance of ${formatMoney(currentProfile.balanceCents)}.`;
    error.hidden = false;
  } else if (error.textContent.startsWith("That is more than your available preview balance")) {
    error.hidden = true;
  }
});
document.querySelector("#manage-transfer-pin").addEventListener("click", openPinDialog);
document.querySelectorAll("[data-pin-toggle]").forEach((button) => {
  button.addEventListener("click", () => {
    const input = document.getElementById(button.getAttribute("aria-controls"));
    if (!input) return;
    const label = button.dataset.pinLabel
      || (button.getAttribute("aria-label") || "Show PIN").replace(/^(Show|Hide) /, "");
    button.dataset.pinLabel = label;
    const visible = input.type === "password";
    input.type = visible ? "text" : "password";
    button.classList.toggle("is-visible", visible);
    button.setAttribute("aria-label", `${visible ? "Hide" : "Show"} ${label}`);
    button.setAttribute("aria-pressed", String(visible));
    if (!button.querySelector("svg")) button.textContent = visible ? "Hide" : "Show";
  });
});

document.querySelector("#admin-setup-form").addEventListener("submit", (event) => {
  submitAdminAuthentication(event, true);
});
document.querySelector("#admin-login-form").addEventListener("submit", (event) => {
  submitAdminAuthentication(event, false);
});
document.querySelector("#admin-logout").addEventListener("click", async () => {
  try {
    await apiRequest("/api/admin/logout", { method: "POST" });
    selectedAdminCustomer = null;
    await loadAdminPage();
  } catch (error) {
    showToast(error.message);
  }
});
document.querySelector("#admin-close-detail").addEventListener("click", () => {
  selectedAdminCustomer = null;
  document.querySelector("#admin-customer-detail").hidden = true;
});
document.querySelector("#admin-customer-pin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!selectedAdminCustomer) return;
  const pinInput = document.querySelector("#admin-customer-pin");
  const error = document.querySelector("#admin-customer-pin-error");
  const submitButton = document.querySelector("#admin-view-transactions");
  const pin = pinInput.value;
  pinInput.value = "";
  error.hidden = true;
  submitButton.disabled = true;
  try {
    const result = await apiRequest(
      `/api/admin/customers/${encodeURIComponent(selectedAdminCustomer.id)}/transactions`,
      { method: "POST", body: { pin } },
    );
    renderAdminTransactions(result.transactions);
  } catch (pinError) {
    error.textContent = pinError.message;
    error.hidden = false;
  } finally {
    submitButton.disabled = false;
    resetPinVisibility(event.currentTarget);
  }
});

document.querySelector("#pin-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const error = document.querySelector("#pin-error");
  const saveButton = document.querySelector("#save-pin");
  const currentPin = document.querySelector("#current-pin").value;
  const newPin = document.querySelector("#new-pin").value;
  const confirmation = document.querySelector("#confirm-pin").value;
  const changingPin = Boolean(currentProfile && currentProfile.hasTransferPin);
  error.hidden = true;
  if (changingPin && !/^\d{6}$/.test(currentPin)) {
    error.textContent = "Enter your current 6-digit PIN.";
    error.hidden = false;
    document.querySelector("#current-pin").focus();
    return;
  }
  if (!/^\d{6}$/.test(newPin)) {
    error.textContent = "Choose a PIN with exactly 6 digits.";
    error.hidden = false;
    document.querySelector("#new-pin").focus();
    return;
  }
  if (newPin !== confirmation) {
    error.textContent = "The new PINs do not match.";
    error.hidden = false;
    document.querySelector("#confirm-pin").focus();
    return;
  }
  saveButton.disabled = true;
  try {
    const result = await apiRequest("/api/profile/transfer-pin", {
      method: "PUT",
      body: { currentPin: changingPin ? currentPin : null, newPin },
    });
    currentProfile = result.profile;
    document.querySelector("#pin-dialog").close();
    updateProfileDetails();
    showToast("Transfer PIN saved with your account.");
  } catch (pinError) {
    error.textContent = pinError.message;
    error.hidden = false;
  } finally {
    saveButton.disabled = false;
  }
});

document.querySelector("#search").addEventListener("input", renderTransactions);
document.querySelector("#filter").addEventListener("change", renderTransactions);
document.querySelector("#reset-preview").addEventListener("click", async () => {
  if (!currentProfile || !window.confirm("Reset this profile's preview balance to zero and clear its activity?")) return;
  try {
    const result = await apiRequest("/api/actions/reset-preview", {
      method: "POST",
      body: { confirmation: "RESET" },
    });
    currentProfile = result.profile;
    balanceHidden = false;
    renderDashboard();
    showToast("This profile's preview was reset to ₦0.00.");
  } catch (error) {
    showToast(error.message);
  }
});

document.querySelector("#import-legacy-button").addEventListener("click", () => {
  document.querySelector("#legacy-import-file").click();
});
document.querySelector("#legacy-import-file").addEventListener("change", (event) => {
  importLegacyProfiles(event.currentTarget.files[0]);
  event.currentTarget.value = "";
});
document.querySelector("#account-options").addEventListener("click", () => showToast("Account options are part of the full product experience."));
document.querySelector("#account-details").addEventListener("click", () => {
  if (currentProfile) showToast(`Preview account number: ${currentProfile.accountNumber}. This is not a real bank account.`);
});
document.querySelector("#help-button").addEventListener("click", () => showToast("This preview is not connected to customer support."));
document.querySelector("#notifications").addEventListener("click", () => showToast("No new preview notifications."));

document.querySelector("#nav-toggle").addEventListener("click", () => {
  const nav = document.querySelector("#main-nav");
  nav.classList.toggle("open");
  document.querySelector("#nav-toggle").setAttribute("aria-label", nav.classList.contains("open") ? "Close menu" : "Open menu");
});
document.querySelectorAll("#main-nav a").forEach((link) => {
  link.addEventListener("click", () => document.querySelector("#main-nav").classList.remove("open"));
});
document.querySelector("#sidebar-toggle").addEventListener("click", () => {
  const sidebar = document.querySelector("#sidebar");
  sidebar.classList.toggle("open");
  document.querySelector("#sidebar-toggle").setAttribute("aria-label", sidebar.classList.contains("open") ? "Close menu" : "Open menu");
});
document.querySelectorAll("[data-title]").forEach((link) => {
  link.addEventListener("click", () => {
    document.querySelectorAll("[data-title]").forEach((item) => item.classList.remove("active"));
    link.classList.add("active");
    document.querySelector("#page-title").textContent = link.dataset.title;
    document.querySelector("#sidebar").classList.remove("open");
  });
});
document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
  button.addEventListener("click", () => {
    const nextTheme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    setTheme(nextTheme, true);
  });
});
document.querySelectorAll("[data-year]").forEach((node) => {
  node.textContent = String(new Date().getFullYear());
});

loadTheme();
try {
  rememberedIdentifier = window.localStorage.getItem(LAST_PROFILE_IDENTIFIER_KEY);
} catch (error) {
  console.error("Could not load the last Xenith account identifier.", error);
}
const requestedScreen = new URLSearchParams(window.location.search).get("screen");
if (requestedScreen === "admin") {
  showScreen("admin");
  loadAdminPage();
} else if (requestedScreen === "login") {
  setAuthMode("login");
  showScreen("login");
} else {
  showScreen("home");
}
if (requestedScreen !== "admin") restoreSession();
