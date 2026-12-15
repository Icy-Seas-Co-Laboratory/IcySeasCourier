<script lang="ts">
  import { invoke } from "@tauri-apps/api/core";
  import { onMount } from "svelte";
  import { formatBytes, formatTimestamp, statusLabel } from "./lib/format";
  import type { RegistryAuthorization, WorkspaceFolder, WorkspaceTransfer } from "./lib/types";

  type View = "list" | "tiles" | "hierarchy";
  type Entry = {
    key: string;
    name: string;
    kind: "project" | "transfer" | "folder" | "file";
    subtitle?: string;
    size: number;
    date?: string | null;
    dateLabel?: string;
    open?: () => void;
  };

  export let authorization: RegistryAuthorization;
  export let view: View;
  export let busy: boolean;
  export let portableDownload: boolean;
  export let pausedTransferId: string;
  export let onRefresh: () => Promise<RegistryAuthorization>;
  export let onConnect: () => void;
  export let onUpload: (projectId: string) => void;
  export let onDownload: (transferId: string) => void;
  export let onResume: () => void;

  const views: View[] = ["list", "tiles", "hierarchy"];
  const pageSize = 100;
  let transfers: WorkspaceTransfer[] = [];
  let projectKey = "";
  let transferKey = "";
  let path: string[] = [];
  let folder: WorkspaceFolder | null = null;
  let offset = 0;
  let loading = true;
  let legacy = false;
  let showMetadata = true;
  let error = "";

  $: projects = authorization.projects;
  $: selectedProject = projects.find((project) => (project.project_id ?? project.project_code) === projectKey);
  $: projectTransfers = transfers.filter((item) => item.project_id === projectKey);
  $: selectedTransfer = projectTransfers.find((item) => item.transfer_id === transferKey);
  $: upload = authorization.purpose === "upload";
  $: projectStats = transfers.reduce((stats, transfer) => {
    const total = stats.get(transfer.project_id) ?? { size: 0, count: 0 };
    total.size += transfer.original_bytes;
    total.count += 1;
    stats.set(transfer.project_id, total);
    return stats;
  }, new Map<string, { size: number; count: number }>());

  $: entries = !selectedProject ? projects.map((project): Entry => {
    const key = project.project_id ?? project.project_code;
    const total = projectStats.get(key);
    const count = total?.count ?? 0;
    return {
      key, name: project.name, kind: "project",
      subtitle: [project.short_name, `${count} ${count === 1 ? "transfer" : "transfers"}`].filter(Boolean).join(" · "),
      size: total?.size ?? 0, date: project.created_at, dateLabel: "Created",
      open: () => openProject(key),
    };
  }) : !selectedTransfer ? projectTransfers.map((transfer): Entry => ({
    key: transfer.transfer_id, name: transfer.source_name, kind: "transfer",
    subtitle: `${statusLabel(transfer.status)} · ${transfer.file_count.toLocaleString()} files`,
    size: transfer.original_bytes, date: transfer.verified_at ?? transfer.created_at,
    dateLabel: transfer.verified_at ? "Verified" : "Created",
    open: () => openTransfer(transfer.transfer_id),
  })) : (folder?.entries ?? []).map((item): Entry => ({
    key: `${item.kind}:${item.name}`, name: item.name, kind: item.kind,
    size: item.size, date: item.modified_at, dateLabel: "Modified",
    open: item.kind === "folder" ? () => openFolder([...path, item.name]) : undefined,
  }));

  onMount(() => { void loadTransfers(authorization); });

  async function loadTransfers(access: RegistryAuthorization) {
    const data = await invoke<WorkspaceTransfer[] | null>("workspace_transfers", {
      registryUrl: access.registryUrl,
    }).catch((reason) => {
      error = String(reason);
      return undefined;
    });
    if (data === null) {
      legacy = true;
      transfers = access.downloads.map((dataset) => ({
        ...dataset,
        project_id: dataset.project_id ?? dataset.project_code,
        status: "complete",
        created_at: null,
      }));
    } else if (data) {
      legacy = false;
      transfers = data;
    }
    loading = false;
  }

  async function refresh() {
    loading = true;
    error = "";
    openProject("");
    try {
      const access = await onRefresh();
      await loadTransfers(access);
    } catch (reason) {
      error = String(reason);
      loading = false;
    }
  }

  function openProject(key: string) {
    projectKey = key;
    transferKey = "";
    path = [];
    folder = null;
    error = "";
  }

  function openTransfer(key: string) {
    transferKey = key;
    path = [];
    folder = null;
    void openFolder([]);
  }

  async function openFolder(next: string[], nextOffset = 0) {
    if (legacy) return;
    loading = true;
    error = "";
    try {
      const page = await invoke<WorkspaceFolder>("workspace_folder", {
        registryUrl: authorization.registryUrl,
        transferId: transferKey,
        path: next.join("/"),
        offset: nextOffset,
      });
      path = next;
      offset = nextOffset;
      folder = page;
    } catch (reason) {
      error = String(reason);
    } finally {
      loading = false;
    }
  }
</script>

{#snippet folderBranch(depth: number)}
  {#if depth < path.length}
    <ul>
      <li>
        <button class="text-button" aria-current={depth === path.length - 1 ? "location" : undefined}
          disabled={loading} onclick={() => openFolder(path.slice(0, depth + 1))}>{path[depth]}</button>
        {@render folderBranch(depth + 1)}
      </li>
    </ul>
  {:else}
    {@const childFolders = folder?.entries.filter((item) => item.kind === "folder") ?? []}
    {#if childFolders.length}
      <ul>
        {#each childFolders as item (item.name)}
          <li><button class="text-button" disabled={loading}
            onclick={() => openFolder([...path, item.name])}>{item.name}</button></li>
        {/each}
      </ul>
    {/if}
  {/if}
{/snippet}

<section class="panel wide workspace">
  <div class="section-heading">
    <div><h1>Projects</h1><p class="workspace-endpoint">{authorization.registryUrl} · {upload ? "Upload access" : "Read-only access"}</p></div>
    <div class="heading-actions">
      <button class="secondary small" disabled={loading || busy} onclick={refresh}>Refresh</button>
      <button class="secondary small" disabled={busy} onclick={onConnect}>Switch server or access</button>
    </div>
  </div>
  <div class="workspace-toolbar">
    <nav aria-label="Current folder" class="workspace-path">
      <button class="text-button" disabled={loading} onclick={() => openProject("")}>Projects</button>
      {#if selectedProject}
        <span aria-hidden="true">/</span>
        <button class="text-button" disabled={loading} onclick={() => openProject(projectKey)}>{selectedProject.short_name ?? selectedProject.name}</button>
      {/if}
      {#if selectedTransfer}
        <span aria-hidden="true">/</span>
        <button class="text-button" disabled={loading} onclick={() => openFolder([])}>{selectedTransfer.source_name}</button>
      {/if}
      {#each path as crumb, index}
        <span aria-hidden="true">/</span>
        <button class="text-button" disabled={loading} onclick={() => openFolder(path.slice(0, index + 1))}>{crumb}</button>
      {/each}
    </nav>
    <div class="workspace-views" role="group" aria-label="Workspace view">
      {#each views as option}
        <button class="secondary small" aria-pressed={view === option}
          onclick={() => { view = option; }}>{statusLabel(option)}</button>
      {/each}
    </div>
  </div>

  <div class="workspace-layout" class:split-view={view === "hierarchy"}>
    {#if view === "hierarchy" && projects.length}
      <nav class="workspace-tree" aria-label="Project hierarchy">
        {#each projects as project (project.id)}
          {@const key = project.project_id ?? project.project_code}
          <button class="text-button" aria-expanded={key === projectKey} disabled={loading}
            onclick={() => openProject(key === projectKey ? "" : key)}>{key === projectKey ? "▾" : "▸"} {project.name}</button>
          {#if key === projectKey && projectTransfers.length}
            <ul>
              {#each projectTransfers as transfer (transfer.transfer_id)}
                <li>
                  <button class="text-button" aria-current={transferKey === transfer.transfer_id && !path.length ? "location" : undefined}
                    disabled={loading} onclick={() => openTransfer(transfer.transfer_id)}>{transfer.source_name}</button>
                  {#if transferKey === transfer.transfer_id}
                    {@render folderBranch(0)}
                  {/if}
                </li>
              {/each}
            </ul>
          {/if}
        {/each}
      </nav>
    {/if}

    <div class="workspace-content" aria-busy={loading}>
      {#if selectedTransfer}
        <div class="workspace-transfer">
          <div>
            <h2>{selectedTransfer.source_name}</h2>
            <span>{statusLabel(selectedTransfer.status)} · {selectedTransfer.transfer_id}</span>
          </div>
          {#if !upload}
            {#if pausedTransferId === selectedTransfer.transfer_id}
              <button class="primary small" disabled={busy} onclick={onResume}>Resume or retry download</button>
            {:else}
              <button class="primary small" disabled={busy} onclick={() => selectedTransfer && onDownload(selectedTransfer.transfer_id)}>Download dataset</button>
            {/if}
          {/if}
        </div>
        {#if !upload}
          <label class="workspace-check"><input type="checkbox" bind:checked={portableDownload} disabled={busy} /> Save as a portable dataset folder</label>
        {/if}
      {:else if upload && selectedProject}
        <div class="workspace-transfer">
          <h2>{selectedProject.name}</h2>
          <button class="primary small" disabled={busy} onclick={() => onUpload(projectKey)}>Send dataset</button>
        </div>
      {/if}
      {#if error}
        <p role="alert" class="notice error">{error}</p>
      {:else if loading}
        <p class="empty" role="status">Loading workspace…</p>
      {:else if legacy && (selectedTransfer || upload)}
        <p class="empty">Update this Courier server to browse transfer and folder metadata.</p>
      {:else if entries.length === 0}
        <p class="empty">{!selectedProject
          ? "No projects are assigned to this access. Ask the server administrator to grant project access."
          : !selectedTransfer
            ? upload ? "No transfers under this access yet." : "No verified datasets in this project yet."
            : "This folder is empty."}</p>
      {:else}
        <label class="workspace-check"><input type="checkbox" bind:checked={showMetadata} /> Show size and dates</label>
        <ul class="workspace-entries" class:tiles={view === "tiles"} class:with-metadata={showMetadata} aria-label="Folder contents">
          {#each entries as entry (entry.key)}
            <li>
              {#if entry.open}
                <button class="workspace-entry" onclick={entry.open}>
                  <span class="workspace-entry-icon" aria-hidden="true">{entry.kind === "transfer" ? "▣" : "▰"}</span>
                  <span class="workspace-name"><strong>{entry.name}</strong>{#if entry.subtitle}<small>{entry.subtitle}</small>{/if}</span>
                  {#if showMetadata}<span class="workspace-size">{formatBytes(entry.size)}</span><span class="workspace-date">{entry.date ? `${entry.dateLabel} ${formatTimestamp(entry.date)}` : "—"}</span>{/if}
                </button>
              {:else}
                <div class="workspace-entry">
                  <span class="workspace-entry-icon" aria-hidden="true">▤</span>
                  <span class="workspace-name"><strong>{entry.name}</strong></span>
                  {#if showMetadata}<span class="workspace-size">{formatBytes(entry.size)}</span><span class="workspace-date">{entry.date ? `${entry.dateLabel} ${formatTimestamp(entry.date)}` : "—"}</span>{/if}
                </div>
              {/if}
            </li>
          {/each}
        </ul>
        {#if selectedTransfer && folder && folder.total > pageSize}
          <div class="workspace-pagination">
            <button class="secondary small" disabled={offset === 0} onclick={() => openFolder(path, offset - pageSize)}>Previous</button>
            <span>{offset + 1}–{Math.min(offset + pageSize, folder.total)} of {folder.total}</span>
            <button class="secondary small" disabled={offset + pageSize >= folder.total} onclick={() => openFolder(path, offset + pageSize)}>Next</button>
          </div>
        {/if}
      {/if}
    </div>
  </div>
</section>
