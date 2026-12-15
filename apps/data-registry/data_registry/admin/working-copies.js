(() => {
  const endpoint = "/working-copies";
  const selected = new Set();
  let copies = [];
  let folder = null;
  let requestNumber = 0;
  let updating = false;

  const copyUrl = (id) => `${endpoint}/${encodeURIComponent(id)}`;

  function notice(message) {
    const output = $("#copy-files-dialog").open ? "#copy-files-status" : "#copies-status";
    $(output).textContent = message;
  }

  async function act(action) {
    if (updating) return;
    updating = true;
    try {
      await action();
    } catch (error) {
      if (error.name !== "AbortError") {
        notice(error.message);
        toast(error.message);
      }
    } finally {
      updating = false;
    }
  }

  const write = (path, method, value) => api(path, { method, body: JSON.stringify(value) });

  function renderCopies() {
    const visible = copies.filter((item) => !item.removed_at || $("#show-removed-copies").checked);
    $("#merge-copies").disabled = selected.size < 2;
    $("#copies-table").innerHTML = visible.length
      ? `<table><thead><tr><th>Select</th><th>Name</th><th>Project</th><th>Status</th><th>Updated</th><th>Actions</th></tr></thead><tbody>${visible.map(copyRow).join("")}</tbody></table>`
      : '<div class="empty">No server copies yet. Open a verified transfer and choose Make server copy.</div>';
  }

  function copyRow(item) {
    const id = escapeHtml(item.id);
    const name = escapeHtml(item.name);
    const ready = item.status === "ready" && !item.removed_at;
    const action = (label, key) => `<button type="button" class="secondary" data-copy-action="${key}" data-copy-id="${id}">${label}</button>`;
    const actions = item.removed_at
      ? action("Restore", "restore")
      : `${ready ? action("Browse", "browse") : ""}${item.status === "failed" ? action("Retry", "retry") : ""}${action("Rename", "rename")}${action("Remove", "remove")}`;
    return `<tr><td>${ready ? `<input type="checkbox" data-select-copy="${id}" aria-label="Select ${name}" ${selected.has(item.id) ? "checked" : ""}>` : "—"}</td>
      <td><strong>${name}</strong><span class="sub">${escapeHtml(item.source_transfer_id || (item.source_copy_ids.length ? `Merged from ${item.source_copy_ids.length} copies` : ""))}</span></td>
      <td>${escapeHtml(item.project_name)}</td>
      <td>${badge(item.removed_at ? "removed" : item.status)}${item.error ? `<span class="sub">${escapeHtml(item.error)}</span>` : ""}</td>
      <td>${when(item.updated_at)}</td><td><div class="table-actions">${actions}</div></td></tr>`;
  }

  async function refreshCopies() {
    const request = ++requestNumber;
    const result = await api(endpoint);
    if (request !== requestNumber) return;
    copies = result.copies;
    const available = new Set(copies.filter((item) => item.status === "ready" && !item.removed_at).map((item) => item.id));
    for (const id of selected) if (!available.has(id)) selected.delete(id);
    $("#copies-disabled").hidden = result.enabled;
    $("#copies-management").hidden = !result.enabled;
    renderCopies();
  }

  async function openFolder(item, path = "", offset = 0) {
    const params = new URLSearchParams({ path, offset, limit: 100 });
    const page = await api(`${copyUrl(item.id)}/files?${params}`);
    folder = { item, path, offset, page };
    $("#copy-files-title").textContent = item.name;
    $("#copy-files-id").textContent = `Copy ID ${item.id}`;
    $("#copy-files-path").textContent = path || "/";
    $("#copy-files-up").disabled = !path;
    $("#copy-files-prev").disabled = offset === 0;
    $("#copy-files-next").disabled = offset + 100 >= page.total;
    $("#copy-files-page").textContent = `${page.total ? offset + 1 : 0}–${Math.min(offset + 100, page.total)} of ${page.total}`;
    $("#copy-files-entries").innerHTML = page.entries.length
      ? `<table><thead><tr><th>Name</th><th>Size</th><th>Modified</th><th>Actions</th></tr></thead><tbody>${page.entries.map(fileRow).join("")}</tbody></table>`
      : '<div class="empty">This folder is empty.</div>';
    $("#copy-files-status").textContent = "";
    if (!$("#copy-files-dialog").open) $("#copy-files-dialog").showModal();
  }

  function fileRow(item, index) {
    const name = escapeHtml(item.name);
    return `<tr><td>${item.kind === "folder"
      ? `<button type="button" class="browser-name" data-copy-folder="${index}">${name}/</button>`
      : name}</td><td>${item.size === null ? "—" : bytes(item.size)}</td><td>${when(item.modified_at)}</td>
      <td><div class="table-actions"><button type="button" class="secondary" data-copy-rename-item="${index}">Rename</button>
      <button type="button" class="secondary" data-copy-remove-item="${index}">Remove</button></div></td></tr>`;
  }

  document.addEventListener("courier-console-locked", () => {
    requestNumber++;
    copies = [];
    selected.clear();
    folder = null;
    $("#copies-table").replaceChildren();
    $("#copy-files-entries").replaceChildren();
    $("#copies-status").textContent = "";
    $("#copy-files-status").textContent = "";
    $("#copy-files-title").textContent = "Working copy files";
    $("#copy-files-id").textContent = "";
    $("#copy-files-path").textContent = "";
  });
  document.addEventListener("courier-copies-refresh", () => refreshCopies().catch((error) => {
    if (error.name !== "AbortError") setError(error.message);
  }));
  $("#show-removed-copies").addEventListener("change", renderCopies);
  $("#copies-table").addEventListener("change", (event) => {
    const input = event.target.closest("[data-select-copy]");
    if (!input) return;
    if (input.checked) selected.add(input.dataset.selectCopy);
    else selected.delete(input.dataset.selectCopy);
    $("#merge-copies").disabled = selected.size < 2;
  });
  $("#merge-copies").addEventListener("click", () => act(async () => {
    const name = window.prompt("Name for the merged working copy");
    if (!name?.trim()) return;
    await write(endpoint, "POST", { name, copy_ids: [...selected] });
    selected.clear();
    await refreshCopies();
    notice("Merge queued. The source copies are available while the worker prepares the result.");
  }));
  document.addEventListener("click", (event) => {
    const create = event.target.closest("[data-make-copy]");
    if (!create) return;
    act(async () => {
      if (!(await api(endpoint)).enabled) throw new Error("Server working copies are disabled on this Registry.");
      const name = window.prompt("Name for the working copy", create.dataset.copyName);
      if (!name?.trim()) return;
      await write(endpoint, "POST", { name, transfer_id: create.dataset.makeCopy });
      $("#detail-dialog").close();
      showView("copies");
      notice("Working copy queued.");
    });
  });
  $("#copies-table").addEventListener("click", (event) => {
    const button = event.target.closest("[data-copy-action]");
    const item = copies.find((copy) => copy.id === button?.dataset.copyId);
    if (!item) return;
    act(async () => {
      const action = button.dataset.copyAction;
      if (action === "browse") return openFolder(item);
      let update;
      if (action === "rename") {
        const name = window.prompt("New working-copy name", item.name);
        if (!name?.trim()) return;
        update = { name };
      } else if (action === "remove") {
        if (!window.confirm(`Remove “${item.name}” from the working-copy list? It can be restored.`)) return;
        update = { removed: true };
      } else if (action === "restore") {
        update = { removed: false };
      } else if (action === "retry") {
        update = { retry: true };
      }
      if (!update) return;
      await write(copyUrl(item.id), "PATCH", update);
      await refreshCopies();
      notice("Working copy updated.");
    });
  });
  $("#copy-files-entries").addEventListener("click", (event) => act(async () => {
    if (!folder) return;
    const button = event.target.closest("button");
    if (!button) return;
    const { copyFolder, copyRenameItem, copyRemoveItem } = button.dataset;
    const item = folder.page.entries[Number(copyFolder ?? copyRenameItem ?? copyRemoveItem)];
    if (!item) return;
    const path = [folder.path, item.name].filter(Boolean).join("/");
    if (copyFolder !== undefined) return openFolder(folder.item, path);
    let newName = null;
    if (copyRenameItem !== undefined) {
      newName = window.prompt("New file or folder name", item.name);
      if (!newName || newName === item.name) return;
    } else if (!window.confirm(`Remove “${item.name}” from this working copy?`)) {
      return;
    }
    await write(`${copyUrl(folder.item.id)}/edit`, "POST", { path, new_name: newName });
    await openFolder(folder.item, folder.path, folder.offset);
    notice(newName ? "Renamed." : "Moved to the working copy’s recovery folder.");
  }));
  $("#copy-files-up").addEventListener("click", () => act(
    () => openFolder(folder.item, folder.path.split("/").slice(0, -1).join("/")),
  ));
  $("#copy-files-refresh").addEventListener("click", () => act(
    () => openFolder(folder.item, folder.path, folder.offset),
  ));
  $("#copy-files-prev").addEventListener("click", () => act(
    () => openFolder(folder.item, folder.path, folder.offset - 100),
  ));
  $("#copy-files-next").addEventListener("click", () => act(
    () => openFolder(folder.item, folder.path, folder.offset + 100),
  ));
})();
