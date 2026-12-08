/* WAL inspection recovery console - vanilla JS, no build step. */
(function () {
  "use strict";

  var state = { jobId: null, analysis: null, meta: null, sampleMeta: null, selectedSeq: null };

  var ISSUE_LABELS = {
    bad_magic: "WAL 魔数非法",
    bad_header_checksum: "WAL 头部校验失败",
    bad_format_version: "WAL 格式版本不支持",
    bad_page_size: "WAL 页大小非法",
    truncated_frame_header: "帧头截断（文件不完整）",
    truncated_frame_page: "帧页数据截断（日志截断）",
    salt_mismatch: "salt 纪元不一致",
    checksum_mismatch: "帧累计校验和不匹配（内容损坏）",
    bad_frame_page_number: "帧页号非法"
  };

  // --------------------------------------------------------------- helpers
  function $(id) { return document.getElementById(id); }

  function esc(v) {
    if (v === null || v === undefined) return "";
    return String(v)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmtSize(n) {
    if (n === null || n === undefined) return "—";
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KiB";
    return (n / (1024 * 1024)).toFixed(2) + " MiB";
  }

  function shortSha(s) { return s ? s.slice(0, 12) + "…" : "—"; }

  var toastTimer = null;
  function toast(msg, kind) {
    var t = $("toast");
    t.textContent = msg;
    t.className = "toast" + (kind ? " toast-" + kind : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { t.className = "toast hidden"; }, 3800);
  }

  function setBusy(btn, busy, busyText) {
    if (!btn) return;
    btn.disabled = busy;
    if (busy) {
      btn.dataset.label = btn.textContent;
      btn.innerHTML = '<span class="spinner"></span> ' + esc(busyText || "处理中…");
    } else if (btn.dataset.label) {
      btn.textContent = btn.dataset.label;
    }
  }

  async function postJSON(url, body, btn) {
    setBusy(btn, true);
    try {
      var resp = await fetch(url, { method: "POST", body: body });
      var data = await resp.json().catch(function () { return null; });
      if (!resp.ok || !data) {
        var msg = (data && data.error) || ("请求失败（HTTP " + resp.status + "）");
        throw new Error(msg);
      }
      return data;
    } finally {
      setBusy(btn, false);
    }
  }

  async function getJSON(url) {
    var resp = await fetch(url);
    var data = await resp.json().catch(function () { return null; });
    if (!resp.ok || !data) {
      throw new Error((data && data.error) || ("请求失败（HTTP " + resp.status + "）"));
    }
    return data;
  }

  // --------------------------------------------------------------- file pickers
  function bindDropzone(inputId, labelId, dropId) {
    var input = $(inputId), label = $(labelId), dz = $(dropId);
    function refresh() {
      if (input.files && input.files.length) {
        label.textContent = input.files[0].name + "（" + fmtSize(input.files[0].size) + "）";
        dz.classList.add("has-file");
      } else {
        label.textContent = "未选择文件";
        dz.classList.remove("has-file");
      }
    }
    input.addEventListener("change", refresh);
    ["dragenter", "dragover"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.add("dragover"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      dz.addEventListener(ev, function (e) { e.preventDefault(); dz.classList.remove("dragover"); });
    });
    dz.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        try {
          var dt = new DataTransfer();
          dt.items.add(e.dataTransfer.files[0]);
          input.files = dt.files;
          refresh();
        } catch (err) { /* older browsers: user can pick manually */ }
      }
    });
  }
  bindDropzone("main-input", "main-file-label", "main-drop");
  bindDropzone("wal-input", "wal-file-label", "wal-drop");

  // --------------------------------------------------------------- job rendering
  function renderJob(data, sampleMeta) {
    state.jobId = data.job_id;
    state.analysis = data.analysis;
    state.meta = data.meta || null;
    state.sampleMeta = sampleMeta || data.sample_meta || null;
    state.selectedSeq = null;

    $("form-error").textContent = "";
    $("result-section").classList.remove("hidden");
    renderIssue(state.analysis);
    renderWalMeta(state.analysis);
    renderCommits(state.analysis);
    renderFrames(state.analysis);
    renderJobMeta();
    resetPreview();

    $("result-section").scrollIntoView({ behavior: "smooth", block: "start" });

    // Sample flow: jump straight to the recommended recovery commit.
    var rec = state.sampleMeta && state.sampleMeta.expected && state.sampleMeta.expected.recommended_commit;
    if (rec && state.analysis.commits.some(function (c) { return c.seq === rec; })) {
      selectCommit(rec);
    }
  }

  function renderIssue(a) {
    var box = $("issue-banner");
    if (a.issue) {
      var labels = ISSUE_LABELS[a.issue.kind] || a.issue.kind;
      box.className = "issue-banner issue-bad";
      box.innerHTML =
        '<div class="issue-title">⚠️ 首处异常：' + esc(labels) +
        ' <span class="offset-chip">' + esc(a.issue.offset_hex) + " / 偏移 " + a.issue.offset + "</span>" +
        (a.issue.frame_index !== null && a.issue.frame_index !== undefined
          ? ' <span class="offset-chip">第 ' + a.issue.frame_index + " 帧</span>" : "") +
        "</div>" +
        '<p class="issue-msg">' + esc(a.issue.message) + "</p>";
    } else if (a.ok) {
      box.className = "issue-banner issue-ok";
      box.innerHTML =
        '<div class="issue-title">✅ WAL 完整：全部 ' + a.valid_frame_count +
        ' 个帧校验通过，共 ' + a.commit_count + " 笔完整提交，未发现损坏或截断。</div>" +
        '<p class="issue-msg">扫描到文件末尾；所有提交帧的累计校验和与 salt 均一致。</p>';
    } else {
      box.className = "issue-banner issue-warn";
      box.innerHTML = '<div class="issue-title">⛔ WAL 无法解析</div>' +
        '<p class="issue-msg">' + esc(a.fatal_error || "未知错误") + "</p>";
    }
  }

  function renderWalMeta(a) {
    var h = a.header || {};
    var items = [
      ["WAL 大小", fmtSize(a.wal_size) + " (" + a.wal_size_hex + ")"],
      ["WAL 魔数", h.magic_hex || "—"],
      ["格式版本", h.format_version || "—"],
      ["数据库页大小", h.page_size ? h.page_size + " B" : "—"],
      ["Checkpoint 序号", h.checkpoint_seq !== undefined ? h.checkpoint_seq : "—"],
      ["Salt-1 / Salt-2", h.salt1 !== undefined ? h.salt1.toString(16).padStart(8, "0").toUpperCase() +
        " / " + h.salt2.toString(16).padStart(8, "0").toUpperCase() : "—"],
      ["校验和字序", a.checksum_word_order ? (a.checksum_word_order === "little-endian" ? "小端（x86 原生）" : "大端") : "—"],
      ["主库基线记录数", a.baseline_row_count !== null && a.baseline_row_count !== undefined
        ? a.baseline_row_count + " 条（" + esc(a.baseline_table || "?") + "）" : "—"],
      ["WAL SHA-256", shortSha(a.sha256)]
    ];
    $("wal-meta-grid").innerHTML = items.map(function (kv) {
      return '<div class="meta-item"><div class="k">' + esc(kv[0]) + '</div><div class="v">' + kv[1] + "</div></div>";
    }).join("");
  }

  function deltaFor(a, idx) {
    var cur = a.commits[idx].row_count;
    if (cur === null || cur === undefined) return null;
    var prev;
    if (idx === 0) prev = a.baseline_row_count;
    else prev = a.commits[idx - 1].row_count;
    if (prev === null || prev === undefined) return null;
    return cur - prev;
  }

  function renderCommits(a) {
    var list = $("commit-list");
    var hint = $("commit-hint");
    if (!a.ok) {
      hint.textContent = "WAL 头部即无法通过校验，没有可列出的提交。";
      list.innerHTML = "";
      return;
    }
    var issueText = a.issue
      ? "扫描在 " + a.issue.offset_hex + " 处停止，仅列出此前通过校验的完整提交。"
      : "WAL 全程校验通过，列出全部完整提交。";
    var pending = a.pending_frame_count ? " 另有 " + a.pending_frame_count +
      " 个已校验帧属于最后一笔未提交事务（无提交标记），已按 SQLite 语义排除。" : "";
    hint.textContent = issueText + pending;

    if (!a.commits.length) {
      list.innerHTML = '<div class="empty-state">在首处异常之前没有任何带提交标记的完整事务，因此没有可恢复的提交。</div>';
      return;
    }

    var rec = state.sampleMeta && state.sampleMeta.expected && state.sampleMeta.expected.recommended_commit;
    list.innerHTML = a.commits.map(function (c, i) {
      var delta = deltaFor(a, i);
      var deltaHtml = "";
      if (delta !== null) {
        if (delta < 0) deltaHtml = '<span class="delta delta-down">减少 ' + (-delta) + " 条 · 疑似删除</span>";
        else if (delta > 0) deltaHtml = '<span class="delta delta-up">新增 ' + delta + " 条</span>";
        else deltaHtml = '<span class="delta delta-flat">记录数不变</span>';
      }
      var recBadge = (rec === c.seq) ? '<span class="reco-badge">样例推荐恢复点</span>' : "";
      return '<button type="button" class="commit-item" data-seq="' + c.seq + '">' +
        '<div class="commit-seq">' + c.seq + "</div>" +
        '<div class="commit-main">' +
          '<div class="commit-line1">提交 #' + c.seq + " · " + c.frame_count + " 个帧 · 库页数 " + c.db_pages +
            recBadge + ' <span class="pick-hint">点击预览 →</span></div>' +
          '<div class="commit-line2">WAL 偏移 ' + c.start_offset_hex + " – " + c.end_offset_hex +
            "（帧 " + c.first_frame + "–" + c.last_frame + "）" +
            (c.table_name ? " · 表 " + esc(c.table_name) : "") + "</div>" +
        "</div>" +
        '<div class="commit-stats">' +
          '<div class="row-count">' + (c.row_count === null || c.row_count === undefined ? "行数统计中不可用" : c.row_count + " 条记录") + "</div>" +
          deltaHtml +
        "</div>" +
      "</button>";
    }).join("");

    Array.prototype.forEach.call(list.querySelectorAll(".commit-item"), function (btn) {
      btn.addEventListener("click", function () { selectCommit(parseInt(btn.dataset.seq, 10)); });
    });
  }

  function renderFrames(a) {
    var caps = 300;
    var frames = a.frames || [];
    var rows = frames.slice(0, caps).map(function (f) {
      var mark = f.is_commit
        ? '<span class="status-ok">提交帧 · 库页数 ' + f.db_pages + "</span>"
        : "—";
      var cks = f.checksum_ok
        ? '<span class="status-ok">✓ 通过</span>'
        : '<span class="status-bad">✗ 失败</span>';
      return "<tr" + (f.checksum_ok ? "" : ' class="row-issue"') + ">" +
        "<td>" + f.index + "</td>" +
        '<td class="mono">' + f.offset_hex + "<br><span>" + f.offset + "</span></td>" +
        "<td>" + f.pgno + "</td>" +
        "<td>" + mark + "</td>" +
        '<td class="mono">' + f.salt1.toString(16).padStart(8, "0") + "</td>" +
        "<td>" + cks + "</td></tr>";
    });

    // Synthetic red row for a truncation / salt issue whose frame was not
    // appended to the verified-frame list.
    if (a.issue && a.issue.frame_index !== null && a.issue.frame_index !== undefined &&
        !frames.some(function (f) { return f.index === a.issue.frame_index; })) {
      rows.push('<tr class="row-issue"><td>' + a.issue.frame_index + "</td>" +
        '<td class="mono">' + esc(a.issue.offset_hex) + "<br><span>" + a.issue.offset + "</span></td>" +
        '<td colspan="3">' + esc(ISSUE_LABELS[a.issue.kind] || a.issue.kind) + "：" + esc(a.issue.message) + "</td>" +
        '<td><span class="status-bad">✗ 停止</span></td></tr>');
    }

    var note = frames.length > caps ? '<p class="table-note">帧较多，明细表仅展示前 ' + caps + " 帧；提交列表与恢复不受影响。</p>" : "";
    $("frame-table").innerHTML =
      "<thead><tr><th>帧 #</th><th>WAL 偏移</th><th>页号</th><th>提交标记</th><th>salt-1</th><th>校验</th></tr></thead>" +
      "<tbody>" + rows.join("") + "</tbody>";
    var wrap = $("frame-table").parentNode;
    var oldNote = wrap.parentNode.querySelector(".frame-note-extra");
    if (oldNote) oldNote.remove();
    if (note) {
      var p = document.createElement("p");
      p.className = "table-note frame-note-extra";
      p.innerHTML = note;
      wrap.parentNode.appendChild(p);
    }
  }

  function renderJobMeta() {
    var m = state.meta;
    if (!m) { $("job-meta").innerHTML = "<p class='hint'>无任务元信息。</p>"; return; }
    var src = m.source || {};
    var srcText = src.type === "sample"
      ? "内置样例：" + esc(src.title || src.case_id || src.case_id || "")
      : "网页上传";
    function fileBlock(role, name, size, sha, url) {
      return '<div class="job-file"><div class="jf-name">' + esc(name) + '</div>' +
        '<div class="jf-meta">' + fmtSize(size) + " · sha256 " + esc(shortSha(sha)) + "</div>" +
        '<a class="link-btn btn-sm" href="' + url + '" download>下载该原件核对</a></div>';
    }
    $("job-meta").innerHTML =
      '<div class="job-meta-grid">' +
      '<div class="job-file"><div class="jf-name">任务 ' + esc(m.job_id.slice(0, 8)) + "…</div>" +
      '<div class="jf-meta">创建于 ' + esc(m.created_utc || "") + "<br>来源：" + srcText + "</div></div>" +
      fileBlock("main", m.original_main_name, m.original_main_size, m.original_main_sha256,
        "/jobs/" + state.jobId + "/original/main") +
      fileBlock("wal", m.original_wal_name, m.original_wal_size, m.original_wal_sha256,
        "/jobs/" + state.jobId + "/original/wal") +
      "</div>" +
      '<p class="hint" style="margin-top:10px">服务端对原件只做字节读取（分析与重建均写入任务目录下的新文件），' +
      "因此原件大小与 SHA-256 在分析前后保持不变；可下载与上传时比对。</p>";
  }

  // --------------------------------------------------------------- preview
  function resetPreview() {
    state.selectedSeq = null;
    $("preview-empty").classList.remove("hidden");
    $("preview-body").classList.add("hidden");
    $("preview-table").innerHTML = "";
    $("preview-meta").innerHTML = "";
    $("preview-note").textContent = "";
    $("download-btn").href = "#";
    Array.prototype.forEach.call(document.querySelectorAll(".commit-item"), function (b) {
      b.classList.remove("active");
    });
  }

  async function selectCommit(seq) {
    if (!state.jobId) return;
    state.selectedSeq = seq;
    Array.prototype.forEach.call(document.querySelectorAll(".commit-item"), function (b) {
      b.classList.toggle("active", parseInt(b.dataset.seq, 10) === seq);
    });
    $("preview-empty").classList.add("hidden");
    $("preview-body").classList.remove("hidden");
    $("preview-meta").innerHTML = '<span class="meta-pill">正在重建提交 #' + seq + " …</span>";
    $("preview-table").innerHTML = "";
    try {
      var data = await getJSON("/api/jobs/" + state.jobId + "/preview/" + seq);
      renderPreview(data);
    } catch (err) {
      $("preview-meta").innerHTML = "";
      $("preview-body").classList.add("hidden");
      $("preview-empty").classList.remove("hidden");
      $("preview-empty").textContent = "预览失败：" + err.message;
      toast(err.message, "error");
    }
  }

  function cellHtml(v) {
    if (v === null || v === undefined) return '<td class="cell-null" style="color:#9aa7b5">NULL</td>';
    if (typeof v === "object" && v.__blob__) {
      return '<td><span class="offset-chip">BLOB · ' + v.length + " 字节</span></td>";
    }
    var s = String(v);
    var long = s.length > 80;
    return '<td' + (s.length > 30 ? ' class="cell-note"' : "") +
      (long ? ' title="' + esc(s) + '"' : "") + ">" + esc(s) + "</td>";
  }

  function renderPreview(d) {
    var c = d.commit;
    $("preview-meta").innerHTML =
      '<span class="meta-pill">提交 #' + c.seq + "</span>" +
      '<span class="meta-pill">WAL 帧 ' + c.first_frame + "–" + c.last_frame + "（" + c.frame_count + " 帧）</span>" +
      '<span class="meta-pill">库页数 ' + c.db_pages + "</span>" +
      '<span class="meta-pill">表 <code>' + esc(d.table || "—") + "</code></span>" +
      '<span class="meta-pill">共 ' + d.total + " 条</span>";

    var head = "<thead><tr>" + d.columns.map(function (col) {
      return "<th>" + esc(col.name) +
        (col.type ? '<span class="col-type">' + esc(col.type) + "</span>" : "") +
        (col.pk ? ' <span class="col-type">PK</span>' : "") + "</th>";
    }).join("") + "</tr></thead>";

    var body = "<tbody>" + d.rows.map(function (row) {
      return "<tr>" + row.map(cellHtml).join("") + "</tr>";
    }).join("") + "</tbody>";
    $("preview-table").innerHTML = head + body;

    $("preview-note").textContent = d.truncated
      ? "记录超过单次预览上限（2000 条），表格仅显示前 2000 条；下载的 SQLite 文件包含全部记录。"
      : (d.rows.length === 0 ? "该提交时点此表为空。" : "");

    var dl = $("download-btn");
    dl.href = d.download_url;
    dl.setAttribute("download", "recovered_commit_" + String(c.seq).padStart(2, "0") + ".sqlite");
  }

  // --------------------------------------------------------------- form / samples
  $("analyze-form").addEventListener("submit", async function (e) {
    e.preventDefault();
    var mainInput = $("main-input"), walInput = $("wal-input");
    if (!mainInput.files.length || !walInput.files.length) {
      $("form-error").textContent = "请同时选择主库文件和 WAL 文件。";
      return;
    }
    $("form-error").textContent = "";
    var fd = new FormData();
    fd.append("main", mainInput.files[0]);
    fd.append("wal", walInput.files[0]);
    var btn = $("analyze-btn");
    try {
      var data = await postJSON("/api/analyze", fd, btn);
      renderJob(data);
      toast("分析完成：发现 " + data.analysis.commit_count + " 笔完整提交" +
        (data.analysis.issue ? "，首处异常已标出" : "，WAL 完整"), "ok");
    } catch (err) {
      $("form-error").textContent = err.message;
      toast(err.message, "error");
    }
  });

  document.addEventListener("click", async function (e) {
    var btn = e.target.closest("[data-sample]");
    if (!btn) return;
    var caseId = btn.getAttribute("data-sample");
    try {
      var data = await postJSON("/api/sample/" + encodeURIComponent(caseId), null, btn);
      renderJob(data, data.sample_meta);
      toast("样例 " + caseId + " 分析完成", "ok");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // If the page is opened with #sample=<id> (convenience), auto-load it.
  var m = location.hash.match(/^#sample=([A-Za-z0-9_-]+)$/);
  if (m) {
    var b = document.querySelector('[data-sample="' + m[1] + '"]');
    if (b) b.click();
  }
})();
