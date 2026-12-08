(() => {
  const $ = (s) => document.querySelector(s);

  const form = $("#url-form");
  const urlInput = $("#url");
  const fetchBtn = $("#fetch-btn");
  const fetchLabel = fetchBtn.querySelector(".label");
  const fetchSpinner = fetchBtn.querySelector(".spinner");
  const pasteBtn = $("#paste-btn");

  const alertBox = $("#alert");
  const result = $("#result");
  const thumb = $("#thumb");
  const titleEl = $("#title");
  const uploaderEl = $("#uploader");
  const sourceEl = $("#source");
  const durationEl = $("#duration");
  const qualityHint = $("#quality-hint");
  const kindBadge = $("#kind-badge");
  const qualitiesEl = $("#qualities");
  const audioChipsEl = $("#audio-chips");
  const qualityLabel = $("#quality-label");
  const audioLabel = $("#audio-label");
  const audioRow = $("#audio-row");
  const preview = $(".preview");
  const downloadBtn = $("#download-btn");

  const progress = $("#progress");
  const progressLabel = $("#progress-label");
  const progressPct = $("#progress-pct");
  const barFill = $("#bar-fill");
  const progressSpeed = $("#progress-speed");
  const saveLink = $("#save-link");

  const VIDEO_TIERS = [
    { mode: "best", label: "Best", height: Infinity },
    { mode: "16k", label: "16K", height: 8640 },
    { mode: "8k", label: "8K", height: 4320 },
    { mode: "4k", label: "4K", height: 2160 },
    { mode: "2k", label: "2K", height: 1440 },
    { mode: "1080", label: "1080p", height: 1080 },
    { mode: "720", label: "720p", height: 720 },
    { mode: "480", label: "480p", height: 480 },
    { mode: "360", label: "360p", height: 360 },
  ];
  const AUDIO_TIERS = [
    { mode: "mp3", label: "MP3", tag: "320k" },
    { mode: "m4a", label: "M4A", tag: "audio" },
  ];

  let current = null;
  let selectedMode = null;
  let pollTimer = null;

  const showAlert = (msg) => {
    alertBox.textContent = msg;
    alertBox.hidden = false;
  };
  const hideAlert = () => { alertBox.hidden = true; };

  const fmtDuration = (secs) => {
    if (!secs) return "";
    const h = Math.floor(secs / 3600);
    const m = Math.floor((secs % 3600) / 60);
    const s = Math.floor(secs % 60);
    return (h ? `${h}:${String(m).padStart(2, "0")}` : `${m}`) +
      `:${String(s).padStart(2, "0")}`;
  };

  const fmtBytes = (n) => {
    if (!n) return "";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(n >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
  };

  const PRETTY = {
    instagram: "Instagram",
    tiktok: "TikTok",
    youtube: "YouTube",
    facebook: "Facebook",
    twitter: "X / Twitter",
    reddit: "Reddit",
    pinterest: "Pinterest",
    vimeo: "Vimeo",
    spotify: "Spotify",
    snapchat: "Snapchat",
  };

  const setLoading = (on) => {
    fetchBtn.disabled = on;
    fetchSpinner.hidden = !on;
    fetchLabel.textContent = on ? "Checking…" : "Download";
  };

  // ---- paste --------------------------------------------------------------
  pasteBtn.addEventListener("click", async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (text) { urlInput.value = text.trim(); urlInput.focus(); }
    } catch {
      urlInput.focus();
    }
  });

  // ---- fetch metadata -----------------------------------------------------
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAlert();
    result.hidden = true;
    stopPolling();

    const url = urlInput.value.trim();
    if (!url) return;

    setLoading(true);
    try {
      const res = await fetch("/api/info", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Could not read that link.");
      render(data);
      result.scrollIntoView({ behavior: "smooth", block: "center" });
    } catch (err) {
      showAlert(err.message || "Something went wrong.");
    } finally {
      setLoading(false);
    }
  });

  // ---- result rendering ---------------------------------------------------
  function render(info) {
    current = info;
    const key = String(info.platform || info.extractor || "").toLowerCase();
    sourceEl.textContent = PRETTY[key] || info.platform || "Video";
    titleEl.textContent = info.title;
    uploaderEl.textContent = info.uploader ? `by ${info.uploader}` : "";

    if (info.duration) {
      durationEl.textContent = fmtDuration(info.duration);
      durationEl.hidden = false;
    } else {
      durationEl.hidden = true;
    }

    if (info.thumbnail) {
      thumb.src = `/api/thumb?u=${encodeURIComponent(info.thumbnail)}`;
    } else {
      thumb.removeAttribute("src");
    }

    const isAudio = info.kind === "audio";
    kindBadge.textContent = isAudio ? "MUSIC" : "VIDEO";
    preview.classList.toggle("square", isAudio);
    audioRow.classList.toggle("solo", isAudio);

    const heights = info.heights || [];
    const maxH = heights.length ? Math.max(...heights) : 0;

    qualityHint.textContent = isAudio
      ? "Audio · MP3 320 kbps"
      : heights.length
        ? `Up to ${maxH >= 8640 ? "16K" : maxH >= 4320 ? "8K" : maxH >= 2160 ? "4K" : maxH >= 1440 ? "2K" : maxH + "p"} available`
        : "Best available quality";

    buildQualities(isAudio, heights, maxH);

    progress.hidden = true;
    saveLink.hidden = true;
    result.hidden = false;
  }

  function buildQualities(isAudio, heights, maxH) {
    qualitiesEl.innerHTML = "";
    audioChipsEl.innerHTML = "";
    selectedMode = null;

    qualityLabel.hidden = isAudio;
    qualitiesEl.hidden = isAudio;
    audioLabel.hidden = isAudio;

    let firstEnabledVideo = null;

    const makeChip = (tier, container) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "q";
      btn.dataset.mode = tier.mode;
      btn.innerHTML = tier.tag
        ? `${tier.label} <span class="q-tag">${tier.tag}</span>`
        : tier.label;

      const isVideoTier = tier.height !== undefined;
      const available = !isVideoTier ||
        !heights.length ||
        tier.height === Infinity ||
        tier.height <= maxH;

      if (!available) {
        btn.disabled = true;
        btn.title = "Not offered by this source";
      }

      btn.addEventListener("click", () => selectMode(tier.mode));
      container.appendChild(btn);
      return { btn, available, isVideoTier };
    };

    VIDEO_TIERS.forEach((tier) => {
      const { available, isVideoTier } = makeChip(tier, qualitiesEl);
      if (available && isVideoTier && !firstEnabledVideo) firstEnabledVideo = tier.mode;
    });

    AUDIO_TIERS.forEach((tier) => makeChip(tier, audioChipsEl));

    // Default: highest real tier the source has, or Best when unknown.
    const fallback = isAudio ? "mp3" : (heights.length ? firstEnabledVideo : "best");
    selectMode(fallback || "best");
  }

  function selectMode(mode) {
    const btn = result.querySelector(`.q[data-mode="${mode}"]`);
    if (!btn || btn.disabled) return;
    selectedMode = mode;
    result.querySelectorAll(".q").forEach((el) => el.classList.remove("selected"));
    btn.classList.add("selected");

    const isAudioMode = mode === "mp3" || mode === "m4a";
    downloadBtn.querySelector("span").textContent =
      isAudioMode ? `Download ${mode.toUpperCase()}` : "Download video";
  }

  downloadBtn.addEventListener("click", () => {
    if (selectedMode) startDownload(selectedMode);
  });

  // ---- downloads ----------------------------------------------------------
  async function startDownload(mode) {
    if (!current) return;
    hideAlert();
    stopPolling();
    downloadBtn.disabled = true;
    progress.hidden = false;
    saveLink.hidden = true;
    barFill.style.width = "0%";
    progressPct.textContent = "0%";
    progressSpeed.textContent = "";
    progressLabel.textContent = "Connecting…";

    const body = {
      url: current.webpage_url,
      mode,
      title: current.title,
      search_query: current.search_query || "",
      outname: current.kind === "audio" ? `${current.uploader} - ${current.title}` : "",
    };

    try {
      const res = await fetch("/api/download", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const job = await res.json();
      if (!res.ok) throw new Error(job.error || "Could not start the download.");
      poll(job.id);
    } catch (err) {
      fail(err.message);
    }
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  function poll(jobId) {
    stopPolling();
    pollTimer = setInterval(async () => {
      try {
        const res = await fetch(`/api/progress/${jobId}`);
        const job = await res.json();
        if (!res.ok) throw new Error(job.error || "Job lost.");
        update(job);
        if (job.status === "done") {
          stopPolling();
          downloadBtn.disabled = false;
          progressLabel.textContent = `Ready — ${fmtBytes(job.size)}`;
          progressPct.textContent = "100%";
          barFill.style.width = "100%";
          progressSpeed.textContent = job.filename || "";
          saveLink.href = `/api/file/${jobId}`;
          saveLink.hidden = false;
          window.location.href = `/api/file/${jobId}`;
        } else if (job.status === "error") {
          stopPolling();
          fail(job.error);
        }
      } catch (err) {
        stopPolling();
        fail(err.message);
      }
    }, 700);
  }

  function update(job) {
    const pct = Math.max(0, Math.min(100, job.percent || 0));
    barFill.style.width = `${pct}%`;
    progressPct.textContent = `${pct.toFixed(0)}%`;
    if (job.status === "running") {
      progressLabel.textContent =
        pct >= 99 ? "Converting…" :
        pct > 0 ? "Downloading…" : "Preparing…";
      const bits = [];
      if (job.speed) bits.push(job.speed);
      if (job.eta) bits.push(`ETA ${job.eta}`);
      progressSpeed.textContent = bits.join(" · ");
    }
  }

  function fail(message) {
    stopPolling();
    downloadBtn.disabled = false;
    progress.hidden = true;
    showAlert(message || "The download failed. Try another quality or check your cookies file.");
  }
})();
