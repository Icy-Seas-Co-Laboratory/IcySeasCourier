<script lang="ts">
  import { invoke } from "@tauri-apps/api/core";
  import { listen, type UnlistenFn } from "@tauri-apps/api/event";
  import { getCurrentWindow } from "@tauri-apps/api/window";
  import { confirm, open, save } from "@tauri-apps/plugin-dialog";
  import { onMount, tick } from "svelte";
  import { formatBytes, formatTimestamp, sourceName, statusLabel } from "./lib/format";
  import WorkspaceBrowser from "./WorkspaceBrowser.svelte";
  import type { DownloadDataset, RegistryAuthorization, RegistryProject, ServerDiscovery, Transfer } from "./lib/types";

  type Step = "home" | "invite" | "source" | "review" | "progress" | "transfers" | "downloads" | "download-progress" | "download-complete";
  interface DeviceAccessStatus {
    hasStoredAuthorization: boolean;
    biometricAvailable: boolean;
    biometricLabel: string;
    authenticationRequired: boolean;
  }
  interface ProgressEvent {
    transferId: string;
    confirmedBytes: number;
    sentBytes: number;
    totalBytes: number;
    currentFile: string;
    status: Transfer["status"];
  }
  interface InventoryProgressEvent {
    transferId: string;
    filesAnalyzed: number;
    totalFiles: number;
    bytesAnalyzed: number;
    totalBytes: number;
    currentPath: string;
    phase: "discovering" | "analyzing" | "packaging" | "complete" | "failed";
  }
  interface TransferSizes {
    originalBytes: number;
    transportBytes: number | null;
  }
  interface FileProgressView {
    id: string;
    relativePath: string;
    size: number;
    status: string;
    packed: boolean;
    active: boolean;
    confirmedBytes: number;
    sentBytes: number;
    transportBytes: number | null;
  }
  interface FileProgressPage {
    files: FileProgressView[];
    total: number;
    offset: number;
    limit: number;
  }
  interface DownloadProgressEvent {
    transferId: string;
    receivedBytes: number;
    totalBytes: number;
    restoredFiles: number;
    totalFiles: number;
    currentFile: string;
  }
  interface DownloadResult {
    transferId: string;
    destination: string;
    restoredFiles: number;
    originalBytes: number;
    transportBytes: number;
  }
  interface ActivityState {
    title: string;
    detail: string;
    startedAt: number;
    updatedAt: number;
    active: boolean;
    outcome: "working" | "success" | "warning";
  }
  interface DiagnosticEvent {
    timestamp: string;
    level: "info" | "warning" | "error" | string;
    message: string;
  }

  const diagnosticsWindow = getCurrentWindow().label === "diagnostics";
  let step: Step = "invite";
  let registryUrl = "https://courier.icyseascolab.io";
  let ssoAvailable = false;
  let connectionMode: "managed" | "manual" = "managed";
  let discovery: ServerDiscovery | null = null;
  let selectedServer = "";
  let workspaceView: "list" | "tiles" | "hierarchy" = "list";
  let ssoPurpose: "upload" | "download" = "download";
  let invitation = "";
  let projectId = "";
  let profileName: string | null = null;
  let projects: RegistryProject[] = [];
  let sourcePath = "";
  let current: Transfer | null = null;
  let transfers: Transfer[] = [];
  let busy = false;
  let error = "";
  let confirmedBytes = 0;
  let sentBytes = 0;
  let uploadRate = 0;
  let lastUploadSample: { bytes: number; at: number } | null = null;
  let currentFile = "";
  let filesExpanded = false;
  let filePage: FileProgressPage | null = null;
  let filePageTransferId = "";
  let fileOffset = 0;
  let refreshingFiles = false;
  let fileStatusError = "";
  let packagedBytes: number | null = null;
  let uploadCommandRunning = false;
  let authorization: RegistryAuthorization | null = null;
  let refreshingTransfers = false;
  let clearingTransfers: "inventorying" | "complete" | null = null;
  let clearingIncomplete = false;
  let refreshingCurrent = false;
  let inventoryProgress: InventoryProgressEvent | null = null;
  let activeInventoryId: string | null = null;
  let inventoryCommandRunning = false;
  let downloads: DownloadDataset[] = [];
  let selectedDownloadId = "";
  let portableDownload = false;
  let activePortableDownload = false;
  let downloadProgress: DownloadProgressEvent | null = null;
  let downloadResult: DownloadResult | null = null;
  let downloadDestination = "";
  let downloadCommandRunning = false;
  let downloadPauseRequested = false;
  let downloadPaused = false;
  let downloadFailed = false;
  let transferSearch = "";
  let downloadRate = 0;
  let lastDownloadSample: { bytes: number; at: number } | null = null;
  let verificationChecks = 0;
  let autoStartUpload = false;
  let clock = Date.now();
  let activity: ActivityState | null = null;
  let activityDestination: Step = "home";
  let deviceAccess: DeviceAccessStatus | null = null;
  let authorizationLocked = false;
  let unlocking = false;
  let pauseRequested = false;
  let diagnostics: DiagnosticEvent[] = [];
  let diagnosticConsole: HTMLDivElement | undefined;
  let diagnosticsBusy = false;
  let diagnosticsFeedback = "";

  onMount(() => {
    if (diagnosticsWindow) {
      document.body.classList.add("diagnostics-mode");
      let unlistenDiagnostics: UnlistenFn | undefined;
      void listen<DiagnosticEvent>("courier://diagnostic", ({ payload }) => {
        void appendDiagnosticEvent(payload);
      }).then((dispose) => {
        unlistenDiagnostics = dispose;
        void loadDiagnostics();
      });
      return () => {
        document.body.classList.remove("diagnostics-mode");
        unlistenDiagnostics?.();
      };
    }
    autoStartUpload = window.localStorage.getItem("courier.autoStartUpload") === "true";
    void loadTransfers();
    void loadRegistryEndpoint();
    void initializeDeviceAccess();
    let unlistenProgress: UnlistenFn | undefined;
    let unlistenInventory: UnlistenFn | undefined;
    let unlistenDownload: UnlistenFn | undefined;
    let unlistenDiagnostics: UnlistenFn | undefined;
    const heartbeatTimer = window.setInterval(() => (clock = Date.now()), 1000);
    const statusTimer = window.setInterval(() => {
      if (step === "progress" && filesExpanded) void refreshFileStatus();
      if (step === "transfers") void refreshActiveTransfers();
      else void refreshVerificationStatus();
    }, 2000);
    void listen<ProgressEvent>("courier://progress", ({ payload }) => {
      if (!current || payload.transferId !== current.id) return;
      const sampleTime = Date.now();
      if (lastUploadSample && payload.sentBytes >= lastUploadSample.bytes) {
        const elapsedSeconds = (sampleTime - lastUploadSample.at) / 1000;
        if (elapsedSeconds > 0 && payload.sentBytes > lastUploadSample.bytes) {
          const instantaneous = (payload.sentBytes - lastUploadSample.bytes) / elapsedSeconds;
          uploadRate = uploadRate === 0 ? instantaneous : uploadRate * 0.7 + instantaneous * 0.3;
        }
      }
      lastUploadSample = { bytes: payload.sentBytes, at: sampleTime };
      confirmedBytes = payload.confirmedBytes;
      sentBytes = payload.sentBytes;
      currentFile = payload.currentFile;
      current = { ...current, status: payload.status };
      if (payload.status === "uploading") {
        touchActivity("Uploading dataset", payload.currentFile || "Transferring the next confirmed part");
      } else if (payload.status === "finalizing") {
        touchActivity("Upload received", "Waiting for independent Registry verification");
      } else if (payload.status === "paused") {
        finishActivity("Upload paused", "Confirmed parts are safely recorded", "warning");
      } else if (payload.status === "interrupted") {
        finishActivity("Upload interrupted", "Confirmed parts remain available for resume", "warning");
      }
    }).then((dispose) => (unlistenProgress = dispose));
    void listen<InventoryProgressEvent>("courier://inventory-progress", ({ payload }) => {
      receiveInventoryProgress(payload);
    }).then((dispose) => (unlistenInventory = dispose));
    void listen<DownloadProgressEvent>("courier://download-progress", ({ payload }) => {
      if (payload.transferId === selectedDownloadId) {
        const sampleTime = Date.now();
        if (lastDownloadSample && payload.receivedBytes >= lastDownloadSample.bytes) {
          const elapsedSeconds = (sampleTime - lastDownloadSample.at) / 1000;
          if (elapsedSeconds > 0 && payload.receivedBytes > lastDownloadSample.bytes) {
            const instantaneous = (payload.receivedBytes - lastDownloadSample.bytes) / elapsedSeconds;
            downloadRate = downloadRate === 0 ? instantaneous : downloadRate * 0.7 + instantaneous * 0.3;
          }
        }
        lastDownloadSample = { bytes: payload.receivedBytes, at: sampleTime };
        downloadProgress = payload;
        touchActivity("Retrieving and verifying dataset", payload.currentFile || "Downloading verified transport");
      }
    }).then((dispose) => (unlistenDownload = dispose));
    void listen<DiagnosticEvent>("courier://diagnostic", ({ payload }) => {
      void appendDiagnosticEvent(payload);
    }).then((dispose) => {
      unlistenDiagnostics = dispose;
      void loadDiagnostics();
    });
    return () => {
      window.clearInterval(statusTimer);
      window.clearInterval(heartbeatTimer);
      unlistenProgress?.();
      unlistenInventory?.();
      unlistenDownload?.();
      unlistenDiagnostics?.();
    };
  });

  function beginActivity(title: string, detail: string) {
    activityDestination = step;
    const timestamp = Date.now();
    activity = { title, detail, startedAt: timestamp, updatedAt: timestamp, active: true, outcome: "working" };
  }

  function touchActivity(title: string, detail: string) {
    if (!activity?.active) activityDestination = step;
    const timestamp = Date.now();
    activity = {
      title,
      detail,
      startedAt: activity?.active ? activity.startedAt : timestamp,
      updatedAt: timestamp,
      active: true,
      outcome: "working",
    };
  }

  function finishActivity(title: string, detail: string, outcome: "success" | "warning" = "success") {
    const timestamp = Date.now();
    activity = { title, detail, startedAt: activity?.startedAt ?? timestamp, updatedAt: timestamp, active: false, outcome };
  }

  function duration(seconds: number): string {
    const value = Math.max(0, Math.floor(seconds));
    if (value < 60) return `${value}s`;
    const minutes = Math.floor(value / 60);
    const remainder = value % 60;
    return `${minutes}m ${remainder.toString().padStart(2, "0")}s`;
  }

  function activityAge(): string {
    if (!activity) return "";
    return duration((clock - activity.updatedAt) / 1000);
  }

  function activityElapsed(): string {
    if (!activity) return "";
    return duration((clock - activity.startedAt) / 1000);
  }

  function saveAutoStartPreference() {
    window.localStorage.setItem("courier.autoStartUpload", String(autoStartUpload));
  }

  function goHome() {
    step = "home";
    error = "";
    if (!busy) activity = null;
  }

  async function loadDiagnostics() {
    try {
      const snapshot = await invoke<DiagnosticEvent[]>("diagnostic_events");
      const knownEvents = new Set(snapshot.map((event) => `${event.timestamp}\n${event.level}\n${event.message}`));
      diagnostics = [
        ...snapshot,
        ...diagnostics.filter((event) => !knownEvents.has(`${event.timestamp}\n${event.level}\n${event.message}`)),
      ].slice(-5000);
      const recovery = snapshot.find((event) => event.message.startsWith("Local database corruption detected."));
      if (recovery && !activity) {
        const recoveredAt = Date.parse(recovery.timestamp) || Date.now();
        activityDestination = "home";
        activity = {
          title: "Local state recovered",
          detail: "The damaged database was preserved; local history and resumable state were not restored. See Diagnostics for details.",
          startedAt: recoveredAt,
          updatedAt: recoveredAt,
          active: false,
          outcome: "warning",
        };
      }
    } catch (reason) {
      diagnosticsFeedback = message(reason);
    }
  }

  async function appendDiagnosticEvent(event: DiagnosticEvent) {
    const followLatest = !diagnosticConsole ||
      diagnosticConsole.scrollHeight - diagnosticConsole.scrollTop - diagnosticConsole.clientHeight < 48;
    diagnostics = [...diagnostics.slice(-4999), event];
    if (followLatest) {
      await tick();
      diagnosticConsole?.scrollTo({ top: diagnosticConsole.scrollHeight, behavior: "smooth" });
    }
  }

  async function openDiagnostics() {
    try {
      await invoke("open_diagnostics_window");
    } catch (reason) {
      error = `Could not open diagnostics: ${message(reason)}`;
    }
  }

  function openActivity() {
    step = activityDestination;
    error = "";
  }

  function receiveInventoryProgress(progress: InventoryProgressEvent) {
    const isNewInventory = activeInventoryId !== progress.transferId;
    activeInventoryId = progress.transferId;
    inventoryProgress = progress;
    if (isNewInventory) void loadTransfers();

    if (progress.phase === "complete") {
      inventoryCommandRunning = false;
      finishActivity(
        "Analysis complete",
        `${progress.totalFiles.toLocaleString()} files indexed · ${formatBytes(progress.totalBytes)} ready for review`,
      );
      activityDestination = "review";
      void loadTransfers();
      return;
    }
    if (progress.phase === "failed") {
      inventoryCommandRunning = false;
      finishActivity("Analysis stopped", progress.currentPath || "Courier could not finish preparing this dataset", "warning");
      activityDestination = "source";
      void loadTransfers();
      return;
    }

    const title = progress.phase === "packaging" ? "Packaging dataset" : "Analyzing dataset";
    const fileNumber = Math.min(progress.totalFiles, progress.filesAnalyzed + (progress.currentPath ? 1 : 0));
    const progressDetail = progress.phase === "discovering"
      ? progress.currentPath || "Finding files in the selected source"
      : progress.phase === "packaging"
        ? progress.currentPath || "Creating resumable packages"
        : `${fileNumber.toLocaleString()} of ${progress.totalFiles.toLocaleString()} files · ${formatBytes(progress.bytesAnalyzed)} of ${formatBytes(progress.totalBytes)}${progress.currentPath ? ` · ${progress.currentPath}` : ""}`;
    touchActivity(title, progressDetail);
    inventoryCommandRunning = true;
  }

  function openInvitationEntry() {
    if (busy || uploadCommandRunning || inventoryCommandRunning || downloadCommandRunning) return;
    error = "";
    step = "invite";
  }

  async function checkSsoAvailability(address: string) {
    ssoAvailable = false;
    if (!address) return;
    try {
      const available = await invoke<boolean>("sso_available", { registryUrl: address });
      if (registryUrl.trim() === address) ssoAvailable = available;
    } catch {
      // An invitation can still be entered if optional SSO is unavailable.
    }
  }

  async function discoverServers() {
    error = "";
    discovery = null;
    selectedServer = "";
    busy = true;
    beginActivity("Icy Seas sign-in", "Complete sign-in in your system browser");
    try {
      discovery = await invoke<ServerDiscovery>("discover_servers");
      selectedServer = discovery.servers[0]?.id ?? "";
      activityDestination = "invite";
      finishActivity("Signed in", discovery.servers.length
        ? "Your Courier servers are ready to select"
        : "No Courier servers have been assigned to your account");
    } catch (reason) {
      error = message(reason);
      finishActivity("Could not load Courier servers", error, "warning");
    } finally {
      busy = false;
    }
  }

  function completeConnection(result: RegistryAuthorization) {
    downloadDestination = "";
    downloadPaused = false;
    downloadFailed = false;
    applyAuthorization(result);
    authorizationLocked = false;
    step = "downloads";
    activityDestination = step;
    finishActivity("Connected to Courier", projects.length
      ? `${projects.length} accessible ${projects.length === 1 ? "project" : "projects"}`
      : "Ask this server’s administrator to grant project access");
  }

  async function signInSso() {
    const managed = connectionMode === "managed";
    const address = managed
      ? discovery?.servers.find((server) => server.id === selectedServer)?.url
      : registryUrl.trim();
    if (!address) return;
    error = "";
    busy = true;
    beginActivity("Connecting to server", "Your browser may ask you to confirm your Icy Seas account");
    try {
      const result = await invoke<RegistryAuthorization>("sign_in_sso", {
        registryUrl: address,
        purpose: ssoPurpose,
        managed,
      });
      completeConnection(result);
    } catch (reason) {
      error = message(reason);
      finishActivity("Sign-in failed", error, "warning");
    } finally {
      busy = false;
    }
  }

  async function copyDiagnostics() {
    diagnosticsBusy = true;
    diagnosticsFeedback = "";
    try {
      const report = await invoke<string>("diagnostic_report_text");
      await navigator.clipboard.writeText(report);
      diagnosticsFeedback = "Copied diagnostic report to the clipboard.";
    } catch (reason) {
      diagnosticsFeedback = `Could not copy diagnostics: ${message(reason)}`;
    } finally {
      diagnosticsBusy = false;
    }
  }

  async function saveDiagnostics() {
    diagnosticsFeedback = "";
    diagnosticsBusy = true;
    try {
      const stamp = new Date().toISOString().replace(/[:.]/g, "-");
      const path = await save({
        title: "Save Courier diagnostics",
        defaultPath: `courier-diagnostics-${stamp}.txt`,
        filters: [{ name: "Text report", extensions: ["txt"] }],
      });
      if (!path) return;
      await invoke("save_diagnostic_report", { path });
      diagnosticsFeedback = "Saved diagnostic report.";
    } catch (reason) {
      diagnosticsFeedback = `Could not save diagnostics: ${message(reason)}`;
    } finally {
      diagnosticsBusy = false;
    }
  }

  async function initializeDeviceAccess() {
    try {
      deviceAccess = await invoke<DeviceAccessStatus>("device_access_status");
      authorizationLocked = deviceAccess.hasStoredAuthorization && deviceAccess.authenticationRequired;
      if (deviceAccess.hasStoredAuthorization && !authorizationLocked) await restoreAuthorization();
      if (step === "invite" && !busy && (authorization || authorizationLocked)) {
        step = authorizationLocked ? "home" : "downloads";
      }
    } catch (reason) {
      error = message(reason);
    }
  }

  async function unlockSavedAccess() {
    if (unlocking) return;
    unlocking = true;
    error = "";
    beginActivity(`Waiting for ${deviceAccess?.biometricLabel ?? "device authentication"}`, "Confirm your identity using the system prompt");
    try {
      await invoke("authenticate_device");
      authorizationLocked = false;
      await restoreAuthorization();
      if (authorization) step = "downloads";
      finishActivity("Saved access unlocked", "Courier can resume authorized project work");
    } catch (reason) {
      error = message(reason);
      finishActivity("Saved access remains locked", error, "warning");
    } finally {
      unlocking = false;
    }
  }

  function continueAuthorizedWork() {
    step = "downloads";
  }

  async function loadRegistryEndpoint() {
    try {
      registryUrl = await invoke<string>("registry_endpoint");
    } catch (reason) {
      error = message(reason);
    }
  }

  async function refreshVerificationStatus() {
    if (refreshingCurrent || !current || (current.status !== "finalizing" && current.status !== "verifying")) return;
    refreshingCurrent = true;
    try {
      touchActivity("Independent verification", "Checking Registry verification status");
      current = await invoke<Transfer>("refresh_transfer_status", { transferId: current.id });
      verificationChecks += 1;
      if (current.status === "complete") {
        finishActivity("Dataset verified", "Every logical file matched the immutable manifest");
      } else if (current.status === "failed") {
        finishActivity("Verification failed", "Open the transfer record for verification evidence", "warning");
      } else {
        touchActivity("Independent verification", `Status check ${verificationChecks} · Registry is reconstructing and checking the uploaded dataset`);
      }
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    } finally {
      refreshingCurrent = false;
    }
  }

  async function restoreAuthorization() {
    try {
      const authorization = await invoke<RegistryAuthorization | null>("current_authorization");
      if (authorization) {
        applyAuthorization(authorization);
      }
    } catch (reason) {
      error = message(reason);
    }
  }

  async function loadTransfers() {
    try {
      transfers = await invoke<Transfer[]>("list_transfers");
    } catch (reason) {
      error = message(reason);
    }
  }

  async function acceptInvitation() {
    error = "";
    if (!registryUrl.trim()) {
      error = "Enter your Courier server address.";
      return;
    }
    if (!invitation.trim()) {
      error = "Enter the invitation supplied by your server administrator.";
      return;
    }
    busy = true;
    beginActivity("Authorizing Courier", "Connecting securely to the Registry");
    try {
      const authorization = await invoke<RegistryAuthorization>("exchange_invitation", {
        registryUrl: registryUrl.trim(),
        invitationCode: invitation.trim(),
      });
      invitation = "";
      completeConnection(authorization);
    } catch (reason) {
      error = message(reason);
      finishActivity("Authorization failed", error, "warning");
    } finally {
      busy = false;
    }
  }

  function applyAuthorization(value: RegistryAuthorization) {
    if (authorization && authorization.registryUrl !== value.registryUrl) {
      selectedDownloadId = "";
      downloadDestination = "";
      downloadPaused = false;
      downloadFailed = false;
    }
    authorization = value;
    registryUrl = value.registryUrl;
    projects = value.projects.filter((project) => project.status === "active");
    downloads = value.downloads;
    if (!downloads.some((dataset) => dataset.transfer_id === selectedDownloadId)) {
      selectedDownloadId = downloads[0]?.transfer_id ?? "";
    }
    const project = projects.find((item) => item.project_id === projectId || item.project_code === projectId) ?? projects[0];
    projectId = project?.project_id ?? project?.project_code ?? "";
  }

  async function saveDisplayName() {
    if (profileName === null || !authorization?.user) return;
    const accountId = authorization.user.id;
    busy = true;
    error = "";
    try {
      const user = await invoke<NonNullable<RegistryAuthorization["user"]>>("update_display_name", {
        displayName: profileName.trim(),
      });
      if (authorization?.user?.id === accountId) {
        authorization = { ...authorization, user };
      }
      profileName = null;
    } catch (reason) {
      error = message(reason);
    } finally {
      busy = false;
    }
  }

  async function startDownload(transferId: string) {
    const selected = await open({ directory: true, multiple: false, title: "Choose where to save this dataset" });
    if (typeof selected !== "string") return;
    selectedDownloadId = transferId;
    activePortableDownload = portableDownload;
    downloadDestination = selected;
    downloadProgress = null;
    downloadResult = null;
    downloadRate = 0;
    lastDownloadSample = null;
    downloadPaused = false;
    downloadFailed = false;
    await runDownload();
  }

  async function runDownload() {
    if (!selectedDownloadId || !downloadDestination || downloadCommandRunning) return;
    error = "";
    busy = true;
    downloadCommandRunning = true;
    downloadPauseRequested = false;
    downloadPaused = false;
    downloadFailed = false;
    step = "download-progress";
    beginActivity(downloadProgress ? "Resuming dataset retrieval" : "Preparing dataset retrieval", "Requesting the verified manifest and destination plan");
    try {
      downloadResult = await invoke<DownloadResult>("download_dataset", {
        transferId: selectedDownloadId,
        destinationDirectory: downloadDestination,
        portable: activePortableDownload,
      });
      step = "download-complete";
      activityDestination = step;
      finishActivity("Dataset retrieved and verified", `${downloadResult.restoredFiles.toLocaleString()} files restored successfully`);
    } catch (reason) {
      downloadPaused = true;
      downloadFailed = !downloadPauseRequested;
      if (!downloadPauseRequested) error = message(reason);
      finishActivity(downloadPauseRequested ? "Dataset retrieval paused" : "Dataset retrieval stopped", downloadPauseRequested ? "The destination and partial files are retained for resume" : message(reason), "warning");
    } finally {
      downloadCommandRunning = false;
      downloadPauseRequested = false;
      busy = false;
    }
  }

  async function pauseDownload() {
    if (!downloadCommandRunning || downloadPauseRequested || !selectedDownloadId) return;
    downloadPauseRequested = true;
    error = "";
    touchActivity("Pausing dataset retrieval", "Keeping the selected destination and partial files available for resume");
    try {
      await invoke("pause_download", { transferId: selectedDownloadId });
    } catch (reason) {
      error = message(reason);
      downloadPauseRequested = false;
    }
  }

  function filteredTransfers(): Transfer[] {
    const query = transferSearch.trim().toLocaleLowerCase();
    if (!query) return transfers;
    return transfers.filter((transfer) => [
      sourceName(transfer.source_root),
      transfer.project_id ?? "",
      transfer.status,
      transfer.server_transfer_id ?? "",
    ].some((value) => value.toLocaleLowerCase().includes(query)));
  }

  async function refreshWorkspace() {
    const current = await invoke<RegistryAuthorization | null>("current_authorization");
    if (!current) throw new Error("Reconnect to refresh your project access.");
    applyAuthorization(current);
    return current;
  }

  function downloadPercent(): number {
    if (!downloadProgress) return 0;
    if (downloadProgress.totalBytes > 0) return Math.min(100, downloadProgress.receivedBytes / downloadProgress.totalBytes * 100);
    if (downloadProgress.totalFiles > 0) return Math.min(100, downloadProgress.restoredFiles / downloadProgress.totalFiles * 100);
    return 0;
  }

  async function refreshActiveTransfers() {
    if (refreshingTransfers) return;
    const active = transfers.filter((transfer) => transfer.status === "finalizing" || transfer.status === "verifying");
    if (active.length === 0) return;
    refreshingTransfers = true;
    try {
      await Promise.all(active.map((transfer) => invoke<Transfer>("refresh_transfer_status", { transferId: transfer.id })));
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    } finally {
      refreshingTransfers = false;
    }
  }

  function transferCount(status: "inventorying" | "complete"): number {
    return transfers.filter((transfer) => transfer.status === status).length;
  }

  async function clearTransfers(status: "inventorying" | "complete") {
    const count = transferCount(status);
    if (count === 0 || clearingTransfers) return;
    const description = status === "inventorying"
      ? "abandoned inventory records"
      : "completed transfer history";
    const approved = await confirm(
      `Remove ${count} ${description} from this Mac? Courier's local records and temporary pack cache will be removed. Original datasets and Registry uploads will not be deleted.`,
      { title: "Clear Courier transfers", kind: "warning" },
    );
    if (!approved) return;
    error = "";
    clearingTransfers = status;
    try {
      await invoke<number>("clear_transfers", { status });
      if (current?.status === status) current = null;
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    } finally {
      clearingTransfers = null;
    }
  }

  function incompleteTransferCount(): number {
    return transfers.filter((transfer) => transfer.status !== "complete").length;
  }

  async function clearIncompleteTransfers() {
    const count = incompleteTransferCount();
    if (count === 0 || clearingIncomplete) return;
    const approved = await confirm(
      `Purge ${count} incomplete transfer${count === 1 ? "" : "s"} from this Mac? Local records and temporary pack caches will be removed; original datasets and Registry uploads will not be deleted.`,
      { title: "Purge incomplete transfers", kind: "warning" },
    );
    if (!approved) return;
    error = "";
    clearingIncomplete = true;
    try {
      await invoke<number>("clear_incomplete_transfers");
      current = null;
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    } finally {
      clearingIncomplete = false;
    }
  }

  async function restartTransfer(transfer: Transfer) {
    if (busy || transfer.status === "complete") return;
    const approved = await confirm(
      `Restart analysis for ${sourceName(transfer.source_root)}? The local transfer record and any cached transport packages will be removed; the source data will remain untouched.`,
      { title: "Restart transfer", kind: "warning" },
    );
    if (!approved) return;
    error = "";
    try {
      await invoke<boolean>("clear_transfer", { transferId: transfer.id });
      current = null;
      activeInventoryId = null;
      inventoryProgress = null;
      inventoryCommandRunning = false;
      activity = null;
      sourcePath = transfer.source_root;
      const project = projects.find((item) => item.project_id === transfer.project_id || item.project_code === transfer.project_id);
      projectId = project?.project_id ?? project?.project_code ?? transfer.project_id ?? projectId;
      step = authorization?.purpose === "upload" ? "source" : "invite";
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    }
  }

  async function clearOneTransfer(transfer: Transfer) {
    if (busy || transfer.status === "complete") return;
    const approved = await confirm(
      `Clear ${sourceName(transfer.source_root)} from this Mac? Local records and cached transport packages will be removed; the source data and Registry upload will remain untouched.`,
      { title: "Clear transfer", kind: "warning" },
    );
    if (!approved) return;
    error = "";
    try {
      await invoke<boolean>("clear_transfer", { transferId: transfer.id });
      if (current?.id === transfer.id) current = null;
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
    }
  }

  async function chooseSource(kind: "file" | "folder") {
    const selected = await open({ directory: kind === "folder", multiple: false, title: `Select dataset ${kind}` });
    if (typeof selected === "string") sourcePath = selected;
  }

  async function inventory() {
    if (!sourcePath) {
      error = "Select a file or folder containing the dataset.";
      return;
    }
    busy = true;
    inventoryCommandRunning = true;
    error = "";
    inventoryProgress = null;
    beginActivity("Analyzing dataset", "Discovering files and computing integrity digests");
    try {
      current = await invoke<Transfer>("create_inventory", {
        sourcePath,
        projectId: projectId.trim() || null,
        hashAlgorithm: authorization?.hashAlgorithm ?? "sha256",
      });
      await loadTransferSizes(current.id);
      await loadTransfers();
      if (autoStartUpload) {
        touchActivity("Analysis complete", "Automatic upload is starting");
        await startUpload();
      } else {
        finishActivity("Analysis complete", `${current.file_count.toLocaleString()} files are ready for review`);
        activityDestination = "review";
        if (step === "source") step = "review";
      }
    } catch (reason) {
      error = message(reason);
      finishActivity("Analysis stopped", error, "warning");
    } finally {
      busy = false;
      inventoryCommandRunning = false;
    }
  }

  function startAnother() {
    sourcePath = "";
    current = null;
    inventoryProgress = null;
    packagedBytes = null;
    error = "";
    activity = null;
    step = "source";
  }

  function openTransfer(transfer: Transfer) {
    current = transfer;
    filePage = null; filePageTransferId = ""; fileOffset = 0; fileStatusError = "";
    confirmedBytes = transfer.status === "finalizing" || transfer.status === "verifying" || transfer.status === "complete" ? transfer.original_bytes : 0;
    sentBytes = confirmedBytes;
    uploadRate = 0;
    lastUploadSample = null;
    currentFile = "";
    packagedBytes = null;
    error = "";
    if (transfer.status === "inventorying") {
      sourcePath = transfer.source_root;
      step = "source";
      if (activeInventoryId !== transfer.id || !inventoryCommandRunning) {
        finishActivity("Inventory is not active", "This saved record has no live analysis worker. Restart analysis to try again.", "warning");
        activityDestination = "source";
      }
    } else {
      step = transfer.status === "ready" ? "review" : "progress";
    }
    void loadTransferSizes(transfer.id);
  }

  async function refreshFileStatus() {
    if (!current || refreshingFiles || !filesExpanded) return;
    const transferId = current.id;
    const offset = fileOffset;
    refreshingFiles = true;
    try {
      const page = await invoke<FileProgressPage>("transfer_file_status", { transferId, offset });
      if (current?.id !== transferId || offset !== fileOffset) return;
      filePage = page;
      filePageTransferId = transferId;
      fileStatusError = "";
    } catch (reason) {
      if (current?.id === transferId) fileStatusError = message(reason);
    } finally {
      refreshingFiles = false;
    }
  }

  function toggleFileStatus(event: Event) {
    filesExpanded = (event.currentTarget as HTMLDetailsElement).open;
    if (filesExpanded) {
      if (filePageTransferId !== current?.id) { filePage = null; fileOffset = 0; }
      void refreshFileStatus();
    }
  }

  function changeFilePage(offset: number) {
    fileOffset = Math.max(0, offset);
    filePage = null;
    void refreshFileStatus();
  }

  async function loadTransferSizes(transferId: string) {
    try {
      const sizes = await invoke<TransferSizes>("transfer_sizes", { transferId });
      if (current?.id === transferId) packagedBytes = sizes.transportBytes;
    } catch (reason) {
      error = message(reason);
    }
  }

  function sizeReduction(): string {
    if (!current || packagedBytes === null || current.original_bytes === 0) return "—";
    return `${((1 - packagedBytes / current.original_bytes) * 100).toFixed(1)}%`;
  }

  async function startUpload() {
    if (!current || uploadCommandRunning) return;
    if (authorizationLocked) {
      error = `Unlock saved access with ${deviceAccess?.biometricLabel ?? "device authentication"} before resuming this transfer.`;
      step = "home";
      return;
    }
    step = "progress";
    fileOffset = 0; filePage = null;
    current = { ...current, status: "uploading" };
    error = "";
    uploadCommandRunning = true;
    pauseRequested = false;
    sentBytes = confirmedBytes;
    uploadRate = 0;
    lastUploadSample = null;
    verificationChecks = 0;
    beginActivity("Preparing secure upload", "Registering the dataset and reconciling any confirmed parts");
    try {
      current = await invoke<Transfer>("start_upload", { transferId: current.id });
      if (current.status === "finalizing" || current.status === "verifying") {
        touchActivity("Upload received", "Registry verification is starting; status is checked every two seconds");
      } else if (current.status === "complete") {
        finishActivity("Dataset verified", "Every logical file matched the immutable manifest");
      }
      await loadTransfers();
    } catch (reason) {
      error = message(reason);
      finishActivity("Upload stopped", error, "warning");
      await loadTransfers();
    } finally {
      uploadCommandRunning = false;
      pauseRequested = false;
    }
  }

  async function pauseUpload() {
    if (!current || pauseRequested) return;
    const previousStatus = current.status;
    error = "";
    pauseRequested = true;
    current = { ...current, status: "paused" };
    sentBytes = confirmedBytes;
    finishActivity("Pausing upload", "Stopping the active request; confirmed parts remain resumable", "warning");
    try {
      await invoke("pause_upload", { transferId: current.id });
    } catch (reason) {
      error = message(reason);
      pauseRequested = false;
      current = { ...current, status: previousStatus };
    }
  }

  function progressPercent(): number {
    if (!current || current.original_bytes === 0) return current && ["finalizing", "verifying", "complete"].includes(current.status) ? 100 : 0;
    return Math.min(100, (sentBytes / current.original_bytes) * 100);
  }

  function inventoryPercent(): number {
    if (!inventoryProgress) return 0;
    if (inventoryProgress.totalBytes > 0) return Math.min(100, (inventoryProgress.bytesAnalyzed / inventoryProgress.totalBytes) * 100);
    return inventoryProgress.totalFiles === 0 ? 100 : 0;
  }

  function message(reason: unknown): string {
    return reason instanceof Error ? reason.message : String(reason);
  }
</script>

<svelte:head><title>{diagnosticsWindow ? "Courier Diagnostics" : "Icy Seas Courier"}</title></svelte:head>

{#if diagnosticsWindow}
  <main class="diagnostics-window">
    <header class="diagnostics-window-header">
      <div><p class="eyebrow">Live support feed</p><h1>Courier diagnostics</h1></div>
      <div class="diagnostics-window-actions">
        <span class="live-pill"><i></i>Live</span>
        <button class="secondary small" onclick={loadDiagnostics}>Refresh</button>
        <button class="secondary small" disabled={diagnosticsBusy} onclick={copyDiagnostics}>Copy report</button>
        <button class="primary small" disabled={diagnosticsBusy} onclick={saveDiagnostics}>Save report</button>
      </div>
    </header>
    <p class="diagnostics-window-note">Streaming this session; entries may include local file paths or recovery locations. Reports omit invitation codes, tokens, and signed URL query strings.</p>
    {#if diagnosticsFeedback}<div class="diagnostics-feedback" role="status">{diagnosticsFeedback}</div>{/if}
    <div class="diagnostic-console" bind:this={diagnosticConsole} aria-live="polite" aria-label="Live Courier diagnostic events">
      {#if diagnostics.length === 0}
        <div class="diagnostic-empty">Waiting for diagnostic events…</div>
      {:else}
        {#each diagnostics as event}
          <div class:diagnostic-error={event.level === "error"} class:diagnostic-warning={event.level === "warning"} class="diagnostic-line"><time>{formatTimestamp(event.timestamp)}</time><strong>{event.level.toUpperCase()}</strong><code>{event.message}</code></div>
        {/each}
      {/if}
    </div>
  </main>
{:else}
<div class="shell">
  <header class="masthead">
    <button class="brand" aria-label="Courier home" onclick={goHome}>
      <span class="mark" aria-hidden="true"><span></span></span>
      <span><strong>Icy Seas</strong><small>Courier</small></span>
    </button>
    <div class="masthead-actions">
      <button class="text-button" onclick={openDiagnostics}>Diagnostics</button>
      {#if authorization?.purpose !== "download"}<button class="text-button" onclick={() => { step = "transfers"; loadTransfers(); }}>
        Transfers <span class="count">{transfers.length}</span>
      </button>{/if}
    </div>
  </header>

  <main>
    {#if step !== "home" && step !== "transfers" && step !== "invite" && step !== "downloads"}
      <nav class="steps" aria-label="Transfer setup progress">
        <span class="done">1 <em>Connection</em></span>
        <i></i>
        <span class:active={step === "source"} class:done={step === "review" || step === "download-progress" || step === "download-complete"}>2 <em>{authorization?.purpose === "download" ? "Dataset" : "Source"}</em></span>
        <i></i>
        <span class:active={step === "review" || step === "progress" || step === "download-progress" || step === "download-complete"}>3 <em>{authorization?.purpose === "download" ? "Retrieve" : step === "progress" ? "Transfer" : "Review"}</em></span>
      </nav>
    {/if}

    {#if error}<div class="notice error dismissible" role="alert"><span>{error}</span><button aria-label="Dismiss error" onclick={() => (error = "")}>×</button></div>{/if}

    {#if activity}
      <button type="button" class:working={activity.active} class:success={activity.outcome === "success"} class:warning={activity.outcome === "warning"} class="activity-monitor" aria-live="polite" aria-label={`Open ${activity.title}`} title="Open the related activity" onclick={openActivity}>
        <span class="activity-indicator" aria-hidden="true">{activity.active ? "" : activity.outcome === "success" ? "✓" : "!"}</span>
        <div class="activity-copy"><strong>{activity.title}</strong><span>{activity.detail}</span></div>
        <div class="activity-time">
          {#if activity.active}<strong>{activityAge() === "0s" ? "Working now" : `Still working · update ${activityAge()} ago`}</strong><span>Active for {activityElapsed()}</span>{:else}<strong>{activity.outcome === "success" ? "Complete" : "Attention needed"}</strong><span>{formatTimestamp(new Date(activity.updatedAt).toISOString())}</span>{/if}
        </div>
        <span class="activity-open" aria-hidden="true">Open ›</span>
      </button>
    {/if}

    {#if step === "home"}
      <section class="home">
        <div class="home-hero">
          <div>
            <p class="eyebrow">Secure project delivery</p>
            <h1>Your Courier workspace</h1>
            <p class="lede">Send, resume, and retrieve project datasets with visible progress and verified transfer history.</p>
          </div>
          {#if authorizationLocked}
            <div class="access-card locked">
              <span class="access-icon" aria-hidden="true">◎</span>
              <div><strong>Saved project access is locked</strong><small>Use {deviceAccess?.biometricLabel ?? "device authentication"} instead of entering your Mac password.</small></div>
              <button class="primary" disabled={unlocking} onclick={unlockSavedAccess}>{unlocking ? "Waiting…" : `Unlock with ${deviceAccess?.biometricLabel ?? "Touch ID"}`}</button>
            </div>
          {:else if authorization}
            <div class="access-card">
              <span class="access-dot" aria-hidden="true"></span>
              <div><strong>{authorization.purpose === "download" ? "Project retrieval ready" : "Project upload ready"}</strong><small>{projects.map((project) => project.name).join(" · ")}</small>{#if authorization.user}<small>{authorization.user.display_name} · {authorization.user.id}</small>{/if}</div>
              <button class="primary" onclick={continueAuthorizedWork}>Browse projects</button>
              {#if authorization.user}<button class="secondary" onclick={() => { profileName = authorization?.user?.display_name ?? null; }}>Edit display name</button>{/if}
              <button class="secondary" onclick={openInvitationEntry}>Switch server or access</button>
            </div>
            {#if profileName !== null}
              <form class="access-card" onsubmit={(event) => { event.preventDefault(); void saveDisplayName(); }}>
                <label for="profile-name">Display name</label>
                <input id="profile-name" bind:value={profileName} maxlength={200} required />
                <button class="primary" disabled={busy || !profileName.trim()}>Save</button>
                <button class="secondary" type="button" onclick={() => { profileName = null; }}>Cancel</button>
              </form>
            {/if}
          {:else}
            <div class="access-card new-user">
              <span class="access-icon" aria-hidden="true">→</span>
              <div><strong>Connect this device</strong><small>Sign in with Icy Seas or use access information from your server administrator.</small></div>
              <button class="primary" onclick={openInvitationEntry}>Connect to Courier</button>
            </div>
          {/if}
        </div>

        <div class="home-grid">
          <article class="home-card">
            <p class="eyebrow">Continue work</p>
            <div class="card-heading"><h2>Recent transfers</h2><button class="text-button" onclick={() => { step = "transfers"; loadTransfers(); }}>View all <span class="count">{transfers.length}</span></button></div>
            {#if transfers.length === 0}
              <div class="home-empty"><strong>No transfer history yet</strong><span>Your analyzed, paused, and completed datasets will appear here.</span></div>
            {:else}
              <div class="transfer-list compact-list">
                {#each transfers.slice(0, 4) as transfer}
                  <button class="transfer-row" onclick={() => openTransfer(transfer)}>
                    <div><strong>{sourceName(transfer.source_root)}</strong><small>{transfer.project_id ?? "Project pending"} · {formatBytes(transfer.original_bytes)} · {formatTimestamp(transfer.updated_at)}</small></div>
                    <span class:verified={transfer.status === "complete"} class="status">{statusLabel(transfer.status)}</span>
                  </button>
                {/each}
              </div>
            {/if}
          </article>

          <aside class="home-card quick-start">
            <p class="eyebrow">How Courier works</p>
            <h2>Three clear stages</h2>
            <ol>
              <li><span>1</span><div><strong>Connect</strong><small>Sign in with Icy Seas or connect to a server manually.</small></div></li>
              <li><span>2</span><div><strong>Choose</strong><small>Add a source dataset or select a verified dataset to retrieve.</small></div></li>
              <li><span>3</span><div><strong>Transfer</strong><small>Follow live progress; pause and resume without restarting.</small></div></li>
            </ol>
            {#if authorization}<button class="secondary" onclick={openInvitationEntry}>Switch server or access</button>{/if}
          </aside>
        </div>
      </section>
    {:else if step === "invite"}
      <section class="panel compact connection-panel">
        <h1>Connect to Courier</h1>
        <div class="connection-options" role="group" aria-label="Connection method">
          <button class="secondary" aria-pressed={connectionMode === "managed"} disabled={busy}
            onclick={() => { connectionMode = "managed"; error = ""; }}>Icy Seas account</button>
          <button class="secondary" aria-pressed={connectionMode === "manual"} disabled={busy}
            onclick={() => { connectionMode = "manual"; error = ""; void checkSsoAvailability(registryUrl.trim()); }}>Manual connection</button>
        </div>
        {#if connectionMode === "managed"}
          {#if discovery}
            <div class="session-banner"><i></i><span><strong>{discovery.user.display_name}</strong><small>Directory account · {discovery.user.id}</small></span></div>
            {#if discovery.servers.length}
              <label for="courier-server">Courier server</label>
              <select id="courier-server" bind:value={selectedServer} disabled={busy}>
                {#each discovery.servers as server (server.id)}
                  <option value={server.id}>{server.name} · {server.url}</option>
                {/each}
              </select>
            {:else}
              <p class="notice info">No Courier servers are assigned to your account. Share the directory account ID with your administrator, then refresh the server list.</p>
            {/if}
          {:else}
            <p class="lede">Use your Icy Seas account to find the Courier servers assigned to you.</p>
          {/if}
        {:else}
          <p class="lede">Connect to an independent Courier server, including a server on your local network.</p>
          <label for="registry-url">Courier server address</label>
          <input id="registry-url" bind:value={registryUrl} disabled={busy}
            oninput={() => { ssoAvailable = false; }} onchange={() => checkSsoAvailability(registryUrl.trim())}
            placeholder="192.168.0.7:100" autocomplete="url" autocapitalize="none" spellcheck="false" />
          <p class="hint">Addresses without a scheme use HTTPS. Use the address and invitation supplied by your server administrator.</p>
          <form onsubmit={(event) => { event.preventDefault(); void acceptInvitation(); }}>
            <label for="invitation">Invitation code</label>
            <input id="invitation" type="password" bind:value={invitation} disabled={busy} required autocomplete="off" />
            <button class="primary" disabled={busy || !registryUrl.trim() || !invitation.trim()}>Connect with invitation</button>
          </form>
        {/if}
        {#if (connectionMode === "managed" && discovery?.servers.length) || (connectionMode === "manual" && ssoAvailable)}
          <label for="sso-purpose">Project access</label>
          <select id="sso-purpose" bind:value={ssoPurpose} disabled={busy}>
            <option value="download">Browse and retrieve datasets</option>
            <option value="upload">Send datasets and browse my transfers</option>
          </select>
        {/if}
        <div class="actions split">
          <button class="secondary" disabled={busy} onclick={goHome}>Back to home</button>
          {#if connectionMode === "managed"}
            {#if discovery?.servers.length}
              <button class="secondary" disabled={busy} onclick={discoverServers}>Refresh servers</button>
              <button class="primary" disabled={busy || !selectedServer} onclick={signInSso}>Connect to server</button>
            {:else}
              <button class="primary" disabled={busy} onclick={discoverServers}>{discovery ? "Refresh servers" : "Sign in with Icy Seas"}</button>
            {/if}
          {:else if ssoAvailable}
            <button class="secondary" disabled={busy} onclick={signInSso}>Sign in with this server’s SSO</button>
          {/if}
        </div>
      </section>
    {:else if step === "downloads" && authorization}
      <WorkspaceBrowser {authorization} bind:view={workspaceView} {busy}
        onRefresh={refreshWorkspace} onConnect={openInvitationEntry}
        onUpload={(project) => { projectId = project; step = "source"; }}
        onDownload={startDownload} bind:portableDownload
        pausedTransferId={downloadDestination && downloadPaused ? selectedDownloadId : ""}
        onResume={() => { step = "download-progress"; void runDownload(); }} />
    {:else if step === "download-progress"}
      <section class="panel">
        <p class="eyebrow centered">{downloadPaused ? (downloadFailed ? "Retrieval interrupted" : "Retrieval paused") : "Secure project retrieval"}</p>
        <h1 class="centered">{downloads.find((item) => item.transfer_id === selectedDownloadId)?.source_name ?? selectedDownloadId}</h1>
        <div class="progress-number">{downloadPercent().toFixed(0)}%</div>
        <div class="progress-track" role="progressbar" aria-label="Download progress" aria-valuenow={downloadPercent()} aria-valuemin="0" aria-valuemax="100"><span style={`width: ${downloadPercent()}%`}></span></div>
        <div class="progress-details"><strong>{downloadProgress ? `${formatBytes(downloadProgress.receivedBytes)}${downloadProgress.totalBytes ? ` / ${formatBytes(downloadProgress.totalBytes)}` : ""}` : "Preparing secure download…"}</strong><span>{downloadRate > 0 ? `${formatBytes(downloadRate)}/s · ` : ""}{downloadProgress ? `${downloadProgress.restoredFiles.toLocaleString()} / ${downloadProgress.totalFiles.toLocaleString()} files restored` : "Requesting short-lived access"}</span></div>
        {#if downloadProgress?.currentFile}<div class="current-file"><span>Current activity</span><code>{downloadProgress.currentFile}</code></div>{/if}
        {#if downloadDestination}<div class="provenance download-destination"><span>Destination retained for resume</span><code>{downloadDestination}</code></div>{/if}
        <div class="notice info">Courier downloads the verified transport, safely reconstructs the original paths, and checks every file against the immutable manifest before making the destination visible.</div>
        {#if downloadPaused}
          <div class="actions split"><button class="secondary" disabled={downloadCommandRunning} onclick={() => (step = "downloads")}>Back to datasets</button><button class="primary" disabled={downloadCommandRunning} onclick={runDownload}>{downloadFailed ? "Retry download" : "Resume download"}</button></div>
        {:else}
          <div class="actions split"><button class="secondary" disabled={downloadCommandRunning} onclick={() => (step = "downloads")}>Back to datasets</button><button class="secondary danger" disabled={!downloadCommandRunning || downloadPauseRequested} onclick={pauseDownload}>{downloadPauseRequested ? "Pausing…" : "Pause download"}</button></div>
        {/if}
      </section>
    {:else if step === "download-complete" && downloadResult}
      <section class="panel">
        <div class="state-icon ready" aria-hidden="true">✓</div>
        <p class="eyebrow centered">Dataset retrieved and verified</p>
        <h1 class="centered">{downloads.find((item) => item.transfer_id === downloadResult?.transferId)?.source_name ?? downloadResult.transferId}</h1>
        <div class="summary">
          <div><span>Files restored</span><strong>{downloadResult.restoredFiles.toLocaleString()}</strong></div>
          <div><span>Original size</span><strong>{formatBytes(downloadResult.originalBytes)}</strong></div>
          <div><span>Downloaded</span><strong>{formatBytes(downloadResult.transportBytes)}</strong></div>
          <div><span>Integrity</span><strong>Manifest matched</strong></div>
        </div>
        <div class="provenance"><span>Saved to</span><code>{downloadResult.destination}</code></div>
        <div class="actions"><button class="primary" onclick={() => (step = "downloads")}>Retrieve another dataset</button></div>
      </section>
    {:else if step === "source"}
      <section class="panel">
        <p class="eyebrow">Prepare transfer</p>
        <h1>Choose the source dataset</h1>
        {#if authorization}<div class="session-banner"><i></i><span><strong>Registry authorized</strong><small>{projects.length} active {projects.length === 1 ? "project" : "projects"} · {authorization.registryUrl} · session renews automatically</small></span></div>{/if}
        <div class="field-grid">
          <div>
            <label for="project">Authorized project</label>
            <select id="project" bind:value={projectId}>
              {#each projects as project}
                <option value={project.project_id ?? project.project_code}>{project.name}{project.short_name ? ` (${project.short_name})` : ""}</option>
              {/each}
            </select>
          </div>
          <div>
            <p class="field-label">Source file or folder</p>
            <div class="picker" class:selected={sourcePath !== ""}>
              <span class="folder" aria-hidden="true"></span>
              {#if sourcePath}<span><strong>{sourceName(sourcePath)}</strong><small>{sourcePath}</small></span>{:else}<span><strong>Select a source</strong><small>Files remain in their original location</small></span>{/if}
            </div>
            <div class="source-buttons">
              <button class="secondary" disabled={busy} onclick={() => chooseSource("folder")}>Choose folder</button>
              <button class="secondary" disabled={busy} onclick={() => chooseSource("file")}>Choose file</button>
            </div>
          </div>
        </div>
        {#if current?.status === "inventorying" && !inventoryCommandRunning}
          <div class="notice info stale-inventory-notice">
            <span>This record says “Inventorying,” but Courier has no live analysis worker for it. Analysis cannot resume mid-scan.</span>
            <button class="secondary small" disabled={busy} onclick={() => restartTransfer(current!)}>Restart analysis</button>
          </div>
        {/if}
        {#if busy}
          <div class="analysis-progress" role="status" aria-live="polite">
            <div class="analysis-heading">
              <strong>{inventoryProgress?.phase === "packaging" ? "Creating compressed transfer packages…" : inventoryProgress ? `Analyzed ${inventoryProgress.filesAnalyzed.toLocaleString()} of ${inventoryProgress.totalFiles.toLocaleString()} files…` : "Discovering files…"}</strong>
              {#if inventoryProgress}<span>{formatBytes(inventoryProgress.bytesAnalyzed)} / {formatBytes(inventoryProgress.totalBytes)}</span>{/if}
            </div>
            <div class="progress-track" role="progressbar" aria-label="Dataset analysis progress" aria-valuenow={inventoryPercent()} aria-valuemin="0" aria-valuemax="100"><span style={`width: ${inventoryPercent()}%`}></span></div>
            {#if inventoryProgress?.currentPath}<code>{inventoryProgress.currentPath}</code>{/if}
          </div>
        {/if}
        <label class="preference-toggle"><input type="checkbox" bind:checked={autoStartUpload} onchange={saveAutoStartPreference} disabled={busy}><span><strong>Start upload automatically after analysis</strong><small>Skip the review pause when inventory, hashing, and packaging finish successfully.</small></span></label>
        <div class="actions"><button class="secondary" onclick={goHome}>Back home</button><button class="primary" disabled={busy} onclick={inventory}>{busy ? (inventoryProgress?.phase === "packaging" ? "Packaging…" : "Analyzing…") : autoStartUpload ? "Analyze and upload" : "Review dataset"}</button></div>
      </section>
    {:else if step === "review" && current}
      <section class="panel">
        <div class="state-icon ready" aria-hidden="true">✓</div>
        <p class="eyebrow centered">Ready to transfer</p>
        <h1 class="centered">{sourceName(current.source_root)}</h1>
        <div class="summary">
          <div><span>Project</span><strong>{current.project_id ?? "Assigned by invitation"}</strong></div>
          <div><span>Files</span><strong>{current.file_count.toLocaleString()}</strong></div>
          <div><span>Original size</span><strong>{formatBytes(current.original_bytes)}</strong></div>
          <div><span>Packaged size</span><strong>{packagedBytes === null ? "Calculating…" : formatBytes(packagedBytes)}</strong></div>
          <div><span>Size reduction</span><strong>{sizeReduction()}</strong></div>
          <div><span>Integrity</span><strong>{(authorization?.hashAlgorithm ?? "sha256").toUpperCase()} inventoried</strong></div>
        </div>
        <div class="provenance"><span>Source</span><code>{current.source_root}</code></div>
        <div class="notice info">Courier will register the immutable manifest, then upload each part through short-lived Registry authorization. Uploaded data is not marked scientifically verified.</div>
        <div class="actions split"><button class="secondary" onclick={startAnother}>Choose another source</button><button class="primary" onclick={startUpload}>Upload dataset</button></div>
      </section>
    {:else if step === "progress" && current}
      <section class="panel">
        <p class="eyebrow centered">{current.status === "paused" ? "Transfer paused" : current.status === "complete" ? "Dataset verified" : current.status === "verifying" ? "Verifying integrity" : current.status === "finalizing" ? "Upload received" : "Secure data delivery"}</p>
        <h1 class="centered">{sourceName(current.source_root)}</h1>
        <div class="progress-number">{progressPercent().toFixed(0)}%</div>
        <div class="progress-track" role="progressbar" aria-label="Upload progress" aria-valuenow={progressPercent()} aria-valuemin="0" aria-valuemax="100"><span style={`width: ${progressPercent()}%`}></span></div>
        <div class="progress-details"><strong>{formatBytes(sentBytes)} / {formatBytes(current.original_bytes)}</strong><span>{uploadRate > 0 && current.status === "uploading" ? `${formatBytes(uploadRate)}/s` : statusLabel(current.status)}</span></div>
        {#if current.status === "uploading"}<div class="transfer-telemetry"><span><strong>{formatBytes(confirmedBytes)}</strong><small>Durably confirmed</small></span><span><strong>{formatBytes(Math.max(0, sentBytes - confirmedBytes))}</strong><small>Current request</small></span><span><strong>{activityAge()}</strong><small>Since last byte update</small></span></div>{/if}
        {#if currentFile}<div class="current-file"><span>Current file</span><code>{currentFile}</code></div>{/if}
        <details class="file-status-section" open={filesExpanded} ontoggle={toggleFileStatus}>
          <summary>Files in this transfer <span>{current.file_count.toLocaleString()} files</span></summary>
          <div class="file-status-body">
            <p class="file-status-note">Active files appear first. Files in a packed group upload together and share the group's progress. Files are marked verified only after independent Registry verification completes.</p>
            {#if fileStatusError}<div class="notice error">Could not refresh file status: {fileStatusError}</div>{/if}
            {#if filePage && filePageTransferId === current.id}
              <div class="file-status-list" aria-label="Transfer file statuses">
                {#each filePage.files as file (file.id)}
                  <article class:active-file={file.active} class="file-status-row">
                    <div class="file-status-name"><code>{file.relativePath}</code><small>{formatBytes(file.size)}{file.packed ? " · Packed group" : ""}</small></div>
                    <div class="file-status-progress"><strong class:verified={file.status === "Verified"}>{file.status}</strong>
                      {#if file.transportBytes !== null && file.status !== "Verified" && file.status !== "Uploaded"}
                        <small>{file.packed ? "Group" : "File"}: {formatBytes(file.sentBytes)} / {formatBytes(file.transportBytes)}</small>
                        <small>{formatBytes(file.confirmedBytes)} confirmed</small>
                      {/if}
                    </div>
                  </article>
                {:else}<p class="file-status-note">No files have been indexed for this transfer.</p>{/each}
              </div>
              <div class="file-status-pagination">
                <button class="secondary small" disabled={refreshingFiles || filePage.offset === 0} onclick={() => changeFilePage(filePage!.offset - filePage!.limit)}>Previous</button>
                <span>{filePage.total ? filePage.offset + 1 : 0}–{Math.min(filePage.offset + filePage.files.length, filePage.total)} of {filePage.total.toLocaleString()}</span>
                <button class="secondary small" disabled={refreshingFiles || filePage.offset + filePage.limit >= filePage.total} onclick={() => changeFilePage(filePage!.offset + filePage!.limit)}>Next</button>
                {#if fileOffset > 0}<button class="text-button" disabled={refreshingFiles} onclick={() => changeFilePage(0)}>Show active files</button>{/if}
              </div>
            {:else}<p class="file-status-note">{refreshingFiles ? "Loading file status…" : "File status will refresh shortly."}</p>{/if}
          </div>
        </details>
        {#if current.status === "complete"}
          <div class="notice info">The Registry independently reconstructed every logical file and matched its size and {(authorization?.hashAlgorithm ?? "sha256").toUpperCase()} digest to the immutable manifest.</div>
          {#if current.server_transfer_id}<div class="provenance"><span>Registry transfer</span><code>{current.server_transfer_id}</code></div>{/if}
          <div class="actions"><button class="primary" onclick={() => { step = "transfers"; loadTransfers(); }}>View transfers</button></div>
        {:else if current.status === "verifying"}
          <div class="notice info">The upload is complete. The Registry is independently streaming and checking every logical file.</div>
        {:else if current.status === "finalizing"}
          <div class="notice info">The Registry accepted every object and queued the transfer for independent verification. This dataset is not yet marked complete.</div>
          <div class="actions"><button class="primary" onclick={() => { step = "transfers"; loadTransfers(); }}>View transfers</button></div>
        {:else if current.status === "failed"}
          <div class="notice error">Independent verification failed. The Registry retained the evidence for operator review; this dataset is not marked complete.</div>
          <div class="actions"><button class="primary" onclick={() => { step = "transfers"; loadTransfers(); }}>View transfers</button></div>
        {:else if current.status === "paused" || current.status === "interrupted" || (current.status === "uploading" && !uploadCommandRunning)}
          <div class="notice info">Confirmed parts are safely recorded. Resume will reconcile remote state before sending anything else.</div>
          <div class="actions"><button class="primary" disabled={uploadCommandRunning} onclick={startUpload}>{pauseRequested ? "Pausing…" : uploadCommandRunning ? "Finishing pause…" : current.status === "interrupted" ? "Retry upload" : "Resume upload"}</button></div>
        {:else}
          <div class="connection"><i></i><span>Connection active</span><small>Completed parts are saved continuously</small></div>
          <div class="actions"><button class="secondary" disabled={!uploadCommandRunning || pauseRequested} onclick={pauseUpload}>{pauseRequested ? "Pausing…" : "Pause now"}</button></div>
        {/if}
      </section>
    {:else if step === "transfers"}
      <section class="panel wide">
        <div class="section-heading"><div><p class="eyebrow">Local state</p><h1>Transfers</h1></div><div class="heading-actions"><button class="secondary small" onclick={goHome}>Home</button>{#if authorization}<button class="secondary small" onclick={openInvitationEntry}>Switch server or access</button>{/if}<button class="secondary small" disabled={refreshingTransfers} onclick={refreshActiveTransfers}>{refreshingTransfers ? "Refreshing…" : "Refresh status"}</button><button class="primary small" onclick={() => (step = authorization ? (authorization.purpose === "download" ? "downloads" : "source") : "invite")}>{authorization?.purpose === "download" ? "Browse datasets" : authorization ? "Add dataset" : "Connect to Courier"}</button></div></div>
        {#if incompleteTransferCount() > 0 || transferCount("inventorying") > 0 || transferCount("complete") > 0}
          <div class="cleanup-bar">
            <span>Manage local records</span>
            <div>
              {#if incompleteTransferCount() > 0}<button class="secondary small danger" disabled={busy || clearingIncomplete || clearingTransfers !== null} onclick={clearIncompleteTransfers}>{clearingIncomplete ? "Purging…" : `Purge incomplete (${incompleteTransferCount()})`}</button>{/if}
              {#if transferCount("inventorying") > 0}<button class="secondary small" disabled={busy || clearingTransfers !== null} onclick={() => clearTransfers("inventorying")}>{clearingTransfers === "inventorying" ? "Clearing…" : `Clear inventorying (${transferCount("inventorying")})`}</button>{/if}
              {#if transferCount("complete") > 0}<button class="secondary small" disabled={clearingTransfers !== null} onclick={() => clearTransfers("complete")}>{clearingTransfers === "complete" ? "Clearing…" : `Clear completed (${transferCount("complete")})`}</button>{/if}
            </div>
          </div>
        {/if}
        {#if transfers.length === 0}<div class="empty"><div class="state-icon">↑</div><h2>No transfers yet</h2><p>Start with an invitation and choose a dataset file or folder.</p></div>{:else}
          <label class="transfer-search" for="transfer-search"><span>Find a transfer</span><input id="transfer-search" type="search" bind:value={transferSearch} placeholder="Search dataset, project, status, or Registry ID" /></label>
          {#if filteredTransfers().length === 0}<div class="empty filtered-empty">No transfers match “{transferSearch}”.</div>{:else}
          <div class="transfer-list">
            {#each filteredTransfers() as transfer}
              <div class="transfer-entry">
                <button class="transfer-row" onclick={() => openTransfer(transfer)}>
                  <div><strong>{sourceName(transfer.source_root)}</strong><small>{transfer.project_id ?? "Project pending"} · {transfer.file_count.toLocaleString()} files · {formatBytes(transfer.original_bytes)}</small><small>Updated {formatTimestamp(transfer.updated_at)}{transfer.server_transfer_id ? ` · ${transfer.server_transfer_id}` : ""}</small></div>
                  <span class:verified={transfer.status === "complete"} class="status">{statusLabel(transfer.status)}</span>
                </button>
                {#if transfer.status !== "complete"}<div class="transfer-actions">{#if authorization?.purpose === "upload"}<button class="secondary small" disabled={busy} onclick={() => restartTransfer(transfer)}>Restart analysis</button>{/if}<button class="secondary small danger" disabled={busy || clearingIncomplete} onclick={() => clearOneTransfer(transfer)}>Clear</button></div>{/if}
              </div>
            {/each}
          </div>
          {/if}
        {/if}
      </section>
    {/if}
  </main>

  <footer><span><i></i> Local state available</span><span>Uploads are verified independently by Icy Seas</span><span class="app-version">Courier v{__COURIER_VERSION__}</span></footer>
</div>
{/if}
