function controlPanel() {
  return {
    // Auth
    authChecked: false,
    authenticated: false,
    user: null,
    chunkUploadToken: '',
    loginForm: { username: '', password: '' },
    loginError: '',
    loginBusy: false,

    // Navigation & global state
    tab: 'overview',
    toastMsg: '',
    toastError: false,
    _toastTimer: null,
    _pollTimer: null,

    // Overview
    overview: {
      comfy: { running: false, external: false, status_text: '...', pid: '', default_args: '', prebuilt: false },
      system: { cpu_percent: 0, ram: { percent: 0, used_gb: 0, total_gb: 0 }, disk: { path: '/workspace', free_gb: 0, total_gb: 0, used_percent: 0 }, gpu: { available: false } },
      batch: { running: false, completed: 0, total: 0, summary: '' },
      downloads: { active: false, completed: 0, total: 0 },
      output: { count: 0, latest_mtime: 0, signature: '' },
      secrets: {},
    },
    comfyArgs: '',
    comfyLogs: '',
    logLines: 120,
    logFilter: '',

    // Catalog
    catalog: {
      items: [], total: 0, all_total: 0, page: 1, total_pages: 1,
      types: [], sources: [], sorts: [],
      q: '', type: 'Все типы', source: 'Все источники', hide_cloud: true,
      sort: '📅 Новые сверху (по дате)',
      loading: false,
    },
    selectedTemplate: null,
    templateModelChecks: [],
    templateParallel: 2,
    templateBusy: false,

    // Downloads Drawer
    downloads: { active: false, mode: '', elapsed: '', total: 0, completed: 0, failed: 0, last_line: '', items: [], logs: '' },
    dlDrawerOpen: false,
    dlShowLogs: false,

    // Batch
    batch: {
      workflows: [],
      selectedPath: '',
      nodes: [],
      selectedNode: '',
      prefix: '',
      wfStatus: 'Выберите workflow, нажмите «Взять из ComfyUI» или перетащите API JSON.',
      promptsText: '',
      sequential: true,
      randomizeSeeds: true,
      repeats: 1,
      autoZip: false,
      dragOver: false,
      resolution: {
        supported: false,
        override: false,
        detectedMode: null,
        detectedLabel: '',
        warning: null,
        multiple: 16,
        inputMode: 'megapixels',
        aspectRatio: '16:9',
        megapixels: 1.5,
        width: 1664,
        height: 944,
      },
      state: { running: false, total: 0, completed: 0, succeeded: 0, failed: 0, summary: 'Готов к запуску.', rows: [], logs: '', last_image_url: null, last_image_rel: null, last_prompt: '', elapsed: '' },
    },

    // Output
    output: {
      items: [], total_images: 0, total_videos: 0, shown: 0, total_size_str: '0 B',
      q: '', limit: 50, kind: 'all',
      selected: [],
      archive: { state: 'idle', ready: false, message: '', download_url: null },
      lightbox: null,
      lightboxMeta: null,
      lightboxZoom: false,
      lightboxHideInfo: false,
      lightboxFullscreen: false,
      autoRefresh: true,
      lastSignature: '',
      pendingNewCount: 0,
    },

    // Models & Cache
    models: {
      items: [], folders: ['Все папки'], total_count: 0, filtered_count: 0, total_size_str: '0 B',
      q: '', source: 'Все', folder: 'Все папки', sort: 'Самые тяжёлые',
      selected: [],
      deleteHfCache: true,
      showManualDownloader: false,
      manualUrl: '', manualFolder: 'Автоопределение (Auto-detect)', manualFilename: '',
      batchText: '', batchParallel: 2,
      cacheItems: [], cacheSummary: '', cacheSelected: ['Временные ZIP-архивы панели'],
    },

    // Workspace
    workspace: {
      path: '', parent: '', display_path: '/workspace', q: '',
      entries: [],
      selectedEntry: null,
      renameInput: '',
      newFolder: '',
      editorContent: '',
      editorStatus: '',
      editorDirty: false,
      chunkPercent: 0,
      chunkStatus: 'Файлы передаются частями по 4 MB (в обход лимитов Runpod Proxy).',
      chunkBusy: false,
      archive: { state: 'idle', ready: false, message: '', download_url: null },
      showTerminal: false,
      termCmd: '',
      termOut: '',
    },

    // Extensions
    nodes: { repoUrl: '', logs: '' },

    aspectRatioOptions: ['1:1', '3:2', '2:3', '4:3', '3:4', '16:9', '9:16', '21:9'],

    async init() {
      await this.checkAuth();
      document.addEventListener('fullscreenchange', () => {
        this.output.lightboxFullscreen = !!document.fullscreenElement;
      });
      window.addEventListener('keydown', (e) => {
        if (!this.output.lightbox) return;
        const tag = (e.target && e.target.tagName || '').toLowerCase();
        const inInput = tag === 'input' || tag === 'textarea' || tag === 'select';
        if (e.key === 'Escape') {
          if (this.output.lightboxFullscreen) {
            if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
            this.output.lightboxFullscreen = false;
          } else {
            this.closeLightbox();
          }
          return;
        }
        if (inInput) return;
        if (e.key === 'ArrowRight') this.stepLightbox(1);
        if (e.key === 'ArrowLeft') this.stepLightbox(-1);
        if (e.key === 'f' || e.key === 'F') this.toggleLightboxFullscreen();
        if ((e.key === 'z' || e.key === 'Z') && this.output.lightbox.kind === 'image') this.toggleLightboxZoom();
      });
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && this.authenticated) this.pollTick();
      });
    },

    showToast(msg, isError = false) {
      this.toastMsg = msg;
      this.toastError = isError;
      clearTimeout(this._toastTimer);
      this._toastTimer = setTimeout(() => { this.toastMsg = ''; }, 3500);
    },

    async api(url, options = {}) {
      const resp = await fetch(url, options);
      if (resp.status === 401 && url !== '/api/auth/login') {
        this.authenticated = false;
        this.stopPolling();
        throw new Error('Требуется авторизация');
      }
      const ct = resp.headers.get('content-type') || '';
      const data = ct.includes('application/json') ? await resp.json() : await resp.text();
      if (!resp.ok) {
        const msg = (data && data.detail) || (data && data.message) || `HTTP ${resp.status}`;
        throw new Error(msg);
      }
      return data;
    },

    async checkAuth() {
      try {
        const me = await this.api('/api/auth/me');
        this.authenticated = !!me.authenticated;
        this.user = me.user || null;
        this.chunkUploadToken = me.chunk_upload_token || '';
      } catch (_) {
        this.authenticated = false;
      } finally {
        this.authChecked = true;
      }
      if (this.authenticated) {
        await this.onAuthenticated();
      }
    },

    async submitLogin() {
      this.loginError = '';
      this.loginBusy = true;
      try {
        const res = await this.api('/api/auth/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(this.loginForm),
        });
        this.authenticated = true;
        this.user = res.user;
        this.chunkUploadToken = res.chunk_upload_token || '';
        this.loginForm.password = '';
        await this.onAuthenticated();
      } catch (e) {
        this.loginError = e.message;
      } finally {
        this.loginBusy = false;
      }
    },

    async logout() {
      try { await this.api('/api/auth/logout', { method: 'POST' }); } catch (_) {}
      this.authenticated = false;
      this.stopPolling();
    },

    async onAuthenticated() {
      await Promise.all([
        this.loadOverview(),
        this.loadComfyLogs(),
        this.loadDownloadsStatus(),
      ]);
      this.startPolling();
    },

    async switchTab(name) {
      this.tab = name;
      if (name === 'catalog' && this.catalog.items.length === 0) await this.loadTemplates();
      if (name === 'batch') {
        await this.loadBatchWorkflows();
        await this.loadBatchStatus();
      }
      if (name === 'output') await this.loadOutput();
      if (name === 'models') {
        await Promise.all([this.loadModels(), this.loadCache()]);
      }
      if (name === 'workspace' && this.workspace.entries.length === 0) await this.loadWorkspace('');
      if (name === 'extensions') await this.loadNodeLogs();
    },

    startPolling() {
      this.stopPolling();
      this._pollTimer = setInterval(() => {
        if (!document.hidden && this.authenticated) this.pollTick();
      }, 3000);
    },

    stopPolling() {
      if (this._pollTimer) {
        clearInterval(this._pollTimer);
        this._pollTimer = null;
      }
    },

    async pollTick() {
      try {
        await this.loadOverview();
        if (this.downloads.active || this.dlDrawerOpen) await this.loadDownloadsStatus();
        if (this.tab === 'overview') await this.loadComfyLogs();
        if (this.tab === 'batch' && (this.batch.state.running || this.batch.state.total > 0)) await this.loadBatchStatus();
        if (this.tab === 'output') {
          const outMeta = this.overview.output || {};
          const sig = outMeta.signature || '';
          if (sig && this.output.lastSignature && sig !== this.output.lastSignature) {
            if (this.output.autoRefresh && this.output.selected.length === 0) {
              await this.loadOutput(true);
            } else {
              const currentTotal = (this.output.total_images || 0) + (this.output.total_videos || 0);
              this.output.pendingNewCount = Math.max(1, (outMeta.count || 0) - currentTotal);
            }
          }
          if (this.output.archive.state === 'running') await this.loadArchiveStatus();
        }
        if (this.tab === 'workspace' && this.workspace.archive.state === 'running') await this.loadArchiveStatus();
        if (this.tab === 'extensions') await this.loadNodeLogs();
      } catch (_) {}
    },

    comfyUiUrl() {
      const host = window.location.hostname;
      if (host.includes('-7860.')) {
        return `${window.location.protocol}//${host.replace('-7860.', '-8188.')}`;
      }
      return `${window.location.protocol}//${host}:8188`;
    },

    // Overview & ComfyUI
    async loadOverview() {
      const data = await this.api('/api/overview');
      this.overview = data;
      if (!this.comfyArgs) this.comfyArgs = data.comfy.default_args || '';
    },

    async loadComfyLogs() {
      const data = await this.api(`/api/comfy/logs?lines=${this.logLines}`);
      this.comfyLogs = data.logs || '';
    },

    filteredComfyLogs() {
      const q = this.logFilter.trim().toLowerCase();
      if (!q) return this.comfyLogs;
      return (this.comfyLogs || '').split('\n').filter((l) => l.toLowerCase().includes(q)).join('\n');
    },

    async comfyAction(action) {
      try {
        const body = (action === 'start' || action === 'restart')
          ? JSON.stringify({ args: this.comfyArgs }) : '{}';
        const res = await this.api(`/api/comfy/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body,
        });
        this.showToast(res.message || 'Готово');
        await this.loadOverview();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    // Catalog
    async loadTemplates(reload = false) {
      this.catalog.loading = true;
      try {
        const params = new URLSearchParams({
          q: this.catalog.q,
          type: this.catalog.type,
          source: this.catalog.source,
          hide_cloud: this.catalog.hide_cloud ? '1' : '0',
          sort: this.catalog.sort,
          page: String(this.catalog.page),
          page_size: '48',
          reload: reload ? '1' : '0',
        });
        const data = await this.api(`/api/templates?${params}`);
        this.catalog.items = data.items;
        this.catalog.total = data.total;
        this.catalog.all_total = data.all_total;
        this.catalog.total_pages = data.total_pages;
        this.catalog.types = data.types;
        this.catalog.sources = data.sources;
        this.catalog.sorts = data.sorts;
      } catch (e) {
        this.showToast(e.message, true);
      } finally {
        this.catalog.loading = false;
      }
    },

    async openTemplate(key) {
      try {
        const detail = await this.api(`/api/templates/detail?key=${encodeURIComponent(key)}`);
        this.selectedTemplate = detail;
        this.templateModelChecks = detail.models.filter((m) => !m.present).map((m) => m.id);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async downloadTemplateModels(onlyMissing = true) {
      if (!this.selectedTemplate) return;
      const models = onlyMissing
        ? this.selectedTemplate.models.filter((m) => !m.present).map((m) => m.id)
        : this.templateModelChecks;
      if (!models.length) {
        this.showToast('Нет выбранных отсутствующих моделей');
        return;
      }
      this.templateBusy = true;
      try {
        const res = await this.api('/api/templates/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ key: this.selectedTemplate.key, models, parallel: this.templateParallel }),
        });
        this.showToast(res.message, !res.ok);
        if (res.ok) {
          this.dlDrawerOpen = true;
          await this.loadDownloadsStatus();
        }
      } catch (e) {
        this.showToast(e.message, true);
      } finally {
        this.templateBusy = false;
      }
    },

    async quickDownloadTemplate(item) {
      if (!item || !item.key) return;
      try {
        const res = await this.api('/api/templates/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ key: item.key, models: [], parallel: this.templateParallel }),
        });
        this.showToast(res.message, !res.ok);
        if (res.ok) {
          this.dlDrawerOpen = true;
          await this.loadDownloadsStatus();
        }
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async saveTemplateWorkflow(openInBatch = false) {
      if (!this.selectedTemplate) return;
      try {
        const res = await this.api('/api/templates/save-workflow', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ key: this.selectedTemplate.key }),
        });
        this.showToast(res.message, !res.ok);
        if (openInBatch && res.api_path) {
          this.selectedTemplate = null;
          await this.switchTab('batch');
          this.batch.selectedPath = res.api_path;
          await this.loadBatchFromPath(res.api_path);
        }
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    // Downloads
    async loadDownloadsStatus() {
      const data = await this.api('/api/downloads/status');
      const wasActive = this.downloads.active;
      this.downloads = data;
      if (wasActive && !data.active && this.selectedTemplate) {
        await this.openTemplate(this.selectedTemplate.key);
      }
    },

    async cancelDownloads() {
      try {
        const res = await this.api('/api/downloads/cancel', { method: 'POST' });
        this.showToast(res.message);
        await this.loadDownloadsStatus();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    // Batch
    async loadBatchWorkflows() {
      try {
        const data = await this.api('/api/batch/workflows');
        this.batch.workflows = data.items || [];
        if (!this.batch.selectedPath && this.batch.workflows.length) {
          this.batch.selectedPath = this.batch.workflows[0].path;
          await this.loadBatchFromPath(this.batch.selectedPath);
        }
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    _ratioPair(ar) {
      const m = String(ar || '').match(/(\d+)\s*:\s*(\d+)/);
      return m ? [Math.max(1, Number(m[1])), Math.max(1, Number(m[2]))] : [1, 1];
    },

    _computeDimsFromMp(mp, ar, multiple = 16) {
      const mult = Math.max(1, Number(multiple || 16));
      const total = Math.max(0.1, Number(mp || 1.0)) * 1024 * 1024;
      const [rw, rh] = this._ratioPair(ar);
      const w = Math.max(mult, Math.round(Math.sqrt(total * rw / rh) / mult) * mult);
      const h = Math.max(mult, Math.round(Math.sqrt(total * rh / rw) / mult) * mult);
      return [w, h];
    },

    _applyBatchWorkflowMeta(res) {
      this.batch.nodes = res.nodes || [];
      this.batch.selectedNode = res.default_node || '';
      this.batch.prefix = res.prefix || '';
      this.batch.wfStatus = res.status || '';
      const r = res.resolution || { supported: false };
      if (r.supported) {
        const mult = r.multiple || 16;
        const mp = Number(r.megapixels || 1.0);
        const ar = (r.aspect_ratio && r.aspect_ratio !== 'custom') ? r.aspect_ratio : '16:9';
        const [cw, ch] = (r.width && r.height) ? [r.width, r.height] : this._computeDimsFromMp(mp, ar, mult);
        this.batch.resolution = {
          supported: true,
          override: false,
          detectedMode: r.mode,
          detectedLabel: r.label || '',
          warning: r.warning || null,
          multiple: mult,
          inputMode: (r.mode === 'megapixels' || r.mode === 'scale_megapixels') ? 'megapixels' : 'pixels',
          aspectRatio: ar,
          megapixels: Number(mp.toFixed(2)),
          width: cw,
          height: ch,
        };
      } else {
        this.batch.resolution = {
          supported: false,
          override: false,
          detectedMode: null,
          detectedLabel: r.label || '',
          warning: null,
          multiple: 16,
          inputMode: 'pixels',
          aspectRatio: '16:9',
          megapixels: 1.5,
          width: 1664,
          height: 944,
        };
      }
    },

    setBatchResMode(mode) {
      this.batch.resolution.override = true;
      this.batch.resolution.inputMode = mode;
      if (mode === 'megapixels') {
        const [w, h] = this._computeDimsFromMp(
          this.batch.resolution.megapixels,
          this.batch.resolution.aspectRatio,
          this.batch.resolution.multiple,
        );
        this.batch.resolution.width = w;
        this.batch.resolution.height = h;
      }
    },

    setBatchAspectRatio(ar) {
      this.batch.resolution.override = true;
      this.batch.resolution.aspectRatio = ar;
      const baseMp = this.batch.resolution.inputMode === 'pixels'
        ? this.batchEffectiveMp()
        : this.batch.resolution.megapixels;
      const [w, h] = this._computeDimsFromMp(baseMp, ar, this.batch.resolution.multiple);
      this.batch.resolution.width = w;
      this.batch.resolution.height = h;
      if (this.batch.resolution.inputMode === 'megapixels') {
        this.batch.resolution.megapixels = Number(baseMp.toFixed(2));
      }
    },

    setBatchMegapixels(mp) {
      this.batch.resolution.override = true;
      const cleanMp = Math.max(0.1, Math.min(16, Number(mp || 1.0)));
      this.batch.resolution.megapixels = Number(cleanMp.toFixed(2));
      const [w, h] = this._computeDimsFromMp(cleanMp, this.batch.resolution.aspectRatio, this.batch.resolution.multiple);
      this.batch.resolution.width = w;
      this.batch.resolution.height = h;
    },

    onBatchPixelInput() {
      this.batch.resolution.override = true;
      this.batch.resolution.inputMode = 'pixels';
      this.batch.resolution.megapixels = this.batchEffectiveMp();
    },

    swapBatchDimensions() {
      this.batch.resolution.override = true;
      const w = this.batch.resolution.width;
      const h = this.batch.resolution.height;
      this.batch.resolution.width = h;
      this.batch.resolution.height = w;
      const swapMap = { '16:9': '9:16', '9:16': '16:9', '3:2': '2:3', '2:3': '3:2', '4:3': '3:4', '3:4': '4:3' };
      if (swapMap[this.batch.resolution.aspectRatio]) {
        this.batch.resolution.aspectRatio = swapMap[this.batch.resolution.aspectRatio];
      }
    },

    batchEffectiveMp() {
      const w = Number(this.batch.resolution.width || 0);
      const h = Number(this.batch.resolution.height || 0);
      if (w > 0 && h > 0) return Number(((w * h) / (1024 * 1024)).toFixed(2));
      return Number(this.batch.resolution.megapixels || 0);
    },

    async loadBatchFromPath(path) {
      if (!path) return;
      try {
        const res = await this.api('/api/batch/load-path', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path }),
        });
        this._applyBatchWorkflowMeta(res);
      } catch (e) {
        this.batch.wfStatus = e.message;
        this.showToast(e.message, true);
      }
    },

    async fetchLatestComfyWorkflow() {
      try {
        const res = await this.api('/api/batch/fetch-latest', { method: 'POST' });
        this._applyBatchWorkflowMeta(res);
        this.showToast('Workflow загружен из ComfyUI /history');
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async handleBatchWorkflowFile(file) {
      if (!file) return;
      try {
        const text = await file.text();
        const res = await this.api('/api/batch/load-json', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: file.name, data: text }),
        });
        this._applyBatchWorkflowMeta(res);
        this.showToast(`Загружен ${file.name}`);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async handleBatchPromptsFile(file) {
      if (!file) return;
      this.batch.promptsText = await file.text();
      this.showToast(`Загружены промпты из ${file.name}`);
    },

    async startBatch() {
      try {
        const resCfg = this.batch.resolution;
        const payload = {
          node_selection: this.batch.selectedNode,
          prompts_text: this.batch.promptsText,
          sequential: this.batch.sequential,
          randomize_seeds: this.batch.randomizeSeeds,
          filename_prefix: this.batch.prefix,
          repeats: Number(this.batch.repeats || 1),
          auto_zip: this.batch.autoZip,
        };
        if (resCfg.supported && resCfg.override) {
          payload.resolution_override = {
            enabled: true,
            input_mode: resCfg.inputMode,
            aspect_ratio: resCfg.aspectRatio,
            megapixels: Number(resCfg.megapixels || 1.0),
            width: Number(resCfg.width || 1024),
            height: Number(resCfg.height || 1024),
          };
        }
        const res = await this.api('/api/batch/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        this.showToast(res.message, !res.ok);
        await this.loadBatchStatus();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async stopBatch(interrupt = false) {
      try {
        const res = await this.api('/api/batch/stop', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ interrupt }),
        });
        this.showToast(res.message);
        await this.loadBatchStatus();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async loadBatchStatus() {
      this.batch.state = await this.api('/api/batch/status');
    },

    // Output
    async loadOutput(silent = false) {
      try {
        const params = new URLSearchParams({
          q: this.output.q,
          limit: String(this.output.limit),
          kind: this.output.kind,
        });
        const data = await this.api(`/api/output?${params}`);
        this.output.items = data.items;
        this.output.total_images = data.total_images;
        this.output.total_videos = data.total_videos;
        this.output.shown = data.shown;
        this.output.total_size_str = data.total_size_str;
        this.output.lastSignature = data.signature || (this.overview.output && this.overview.output.signature) || '';
        this.output.pendingNewCount = 0;
        const visibleSet = new Set(data.items.map((i) => i.rel_path));
        this.output.selected = this.output.selected.filter((p) => visibleSet.has(p));
        if (!silent || this.output.archive.state === 'running') {
          await this.loadArchiveStatus();
        }
      } catch (e) {
        if (!silent) this.showToast(e.message, true);
      }
    },

    toggleOutputSelect(relPath) {
      const idx = this.output.selected.indexOf(relPath);
      if (idx >= 0) this.output.selected.splice(idx, 1);
      else this.output.selected.push(relPath);
    },

    async openLightbox(item) {
      this.output.lightbox = item;
      this.output.lightboxMeta = null;
      this.output.lightboxZoom = false;
      try {
        this.output.lightboxMeta = await this.api(`/api/output/meta?path=${encodeURIComponent(item.rel_path)}`);
      } catch (_) {}
    },

    closeLightbox() {
      if (document.fullscreenElement) {
        document.exitFullscreen().catch(() => {});
      }
      this.output.lightboxFullscreen = false;
      this.output.lightboxZoom = false;
      this.output.lightbox = null;
    },

    toggleLightboxZoom() {
      if (!this.output.lightbox || this.output.lightbox.kind !== 'image') return;
      this.output.lightboxZoom = !this.output.lightboxZoom;
    },

    async toggleLightboxFullscreen() {
      const el = this.$refs.lightboxModal;
      if (!el) return;
      try {
        if (!document.fullscreenElement && el.requestFullscreen) {
          await el.requestFullscreen();
          this.output.lightboxFullscreen = true;
          return;
        }
        if (document.fullscreenElement && document.exitFullscreen) {
          await document.exitFullscreen();
          this.output.lightboxFullscreen = false;
          return;
        }
      } catch (_) {}
      this.output.lightboxFullscreen = !this.output.lightboxFullscreen;
    },

    openBatchLastImageLightbox() {
      const rel = this.batch.state.last_image_rel;
      const url = this.batch.state.last_image_url;
      if (!rel || !url) return;
      this.openLightbox({
        rel_path: rel,
        name: rel.split('/').pop(),
        kind: 'image',
        size_str: '',
        url,
      });
    },

    stepLightbox(delta) {
      if (!this.output.lightbox || !this.output.items.length) return;
      const idx = this.output.items.findIndex((i) => i.rel_path === this.output.lightbox.rel_path);
      if (idx < 0) return;
      const next = (idx + delta + this.output.items.length) % this.output.items.length;
      this.openLightbox(this.output.items[next]);
    },

    async deleteOutputPaths(paths) {
      if (!paths.length) return;
      try {
        const res = await this.api('/api/output/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ paths }),
        });
        this.showToast(`Удалено файлов: ${res.removed} (${res.freed_str})`);
        this.output.selected = this.output.selected.filter((p) => !paths.includes(p));
        if (this.output.lightbox && paths.includes(this.output.lightbox.rel_path)) {
          this.closeLightbox();
        }
        await this.loadOutput();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async buildOutputZip(selectedOnly = false) {
      try {
        const body = selectedOnly
          ? { paths: this.output.selected }
          : { q: this.output.q, limit: Number(this.output.limit || 0) };
        const res = await this.api('/api/output/zip', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        this.showToast(res.message, !res.ok);
        await this.loadArchiveStatus();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async loadArchiveStatus() {
      const res = await this.api('/api/archives/status');
      this.output.archive = res.output;
      this.workspace.archive = res.workspace;
    },

    // Models & Cache
    async loadModels() {
      try {
        const params = new URLSearchParams({
          q: this.models.q,
          source: this.models.source,
          folder: this.models.folder,
          sort: this.models.sort,
        });
        const data = await this.api(`/api/models?${params}`);
        this.models.items = data.items;
        this.models.folders = data.folders;
        this.models.total_count = data.total_count;
        this.models.filtered_count = data.filtered_count;
        this.models.total_size_str = data.total_size_str;
        const visibleSet = new Set(data.items.map((i) => i.path));
        this.models.selected = this.models.selected.filter((p) => visibleSet.has(p));
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    selectedModelsSizeStr() {
      const byPath = new Map(this.models.items.map((i) => [i.path, i.size_bytes]));
      let bytes = 0;
      for (const p of this.models.selected) bytes += byPath.get(p) || 0;
      if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
      if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
      return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
    },

    toggleAllModels(checked) {
      this.models.selected = checked ? this.models.items.map((i) => i.path) : [];
    },

    async deleteSelectedModels() {
      if (!this.models.selected.length) return;
      try {
        const res = await this.api('/api/models/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            paths: this.models.selected,
            delete_hf_cache: this.models.deleteHfCache,
          }),
        });
        this.showToast(res.message, !res.ok);
        this.models.selected = [];
        await Promise.all([this.loadModels(), this.loadCache(), this.loadOverview()]);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async startManualUrlDownload() {
      try {
        const res = await this.api('/api/downloads/url', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: this.models.manualUrl,
            folder: this.models.manualFolder,
            filename: this.models.manualFilename,
          }),
        });
        this.showToast(res.message, !res.ok);
        if (res.ok) {
          this.dlDrawerOpen = true;
          await this.loadDownloadsStatus();
        }
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async startManualBatchDownload() {
      try {
        const res = await this.api('/api/downloads/batch-text', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: this.models.batchText, parallel: this.models.batchParallel }),
        });
        this.showToast(res.message, !res.ok);
        if (res.ok) {
          this.dlDrawerOpen = true;
          await this.loadDownloadsStatus();
        }
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async loadCache() {
      const data = await this.api('/api/cache');
      this.models.cacheItems = data.items;
      this.models.cacheSummary = data.summary;
    },

    async clearSelectedCaches() {
      try {
        const res = await this.api('/api/cache/clear', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ labels: this.models.cacheSelected }),
        });
        this.showToast(res.message, !res.ok);
        await Promise.all([this.loadCache(), this.loadOverview()]);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    // Workspace
    async loadWorkspace(path = this.workspace.path) {
      try {
        const params = new URLSearchParams({ path: path || '', q: this.workspace.q || '' });
        const data = await this.api(`/api/workspace/list?${params}`);
        this.workspace.path = data.path;
        this.workspace.parent = data.parent;
        this.workspace.display_path = data.display_path;
        this.workspace.entries = data.entries;
        this.workspace.selectedEntry = null;
        this.workspace.renameInput = '';
        this.workspace.editorContent = '';
        this.workspace.editorStatus = '';
        this.workspace.editorDirty = false;
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async clickWorkspaceEntry(entry) {
      const nextPath = this.workspace.path ? `${this.workspace.path}/${entry.name}` : entry.name;
      if (entry.is_dir) {
        this.workspace.q = '';
        await this.loadWorkspace(nextPath);
        return;
      }
      this.workspace.selectedEntry = entry;
      this.workspace.renameInput = entry.name;
      this.workspace.editorContent = '';
      this.workspace.editorStatus = '';
      this.workspace.editorDirty = false;
      if (entry.editable) {
        try {
          const data = await this.api(`/api/workspace/text?path=${encodeURIComponent(nextPath)}`);
          this.workspace.editorContent = data.content;
          this.workspace.editorStatus = data.message;
        } catch (e) {
          this.workspace.editorStatus = e.message;
        }
      }
    },

    workspaceSelectedRelPath() {
      if (!this.workspace.selectedEntry) return '';
      return this.workspace.path
        ? `${this.workspace.path}/${this.workspace.selectedEntry.name}`
        : this.workspace.selectedEntry.name;
    },

    async saveWorkspaceText() {
      const rel = this.workspaceSelectedRelPath();
      if (!rel) return;
      try {
        const res = await this.api('/api/workspace/text', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: rel, content: this.workspace.editorContent }),
        });
        this.workspace.editorDirty = false;
        this.workspace.editorStatus = res.message;
        this.showToast(res.message);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async createWorkspaceFolder() {
      if (!this.workspace.newFolder.trim()) return;
      try {
        const res = await this.api('/api/workspace/mkdir', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: this.workspace.path, name: this.workspace.newFolder }),
        });
        this.workspace.newFolder = '';
        this.showToast(res.message);
        await this.loadWorkspace(this.workspace.path);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async renameWorkspaceEntry() {
      if (!this.workspace.selectedEntry) return;
      try {
        const res = await this.api('/api/workspace/rename', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            path: this.workspace.path,
            old_name: this.workspace.selectedEntry.name,
            new_name: this.workspace.renameInput,
          }),
        });
        this.showToast(res.message);
        await this.loadWorkspace(this.workspace.path);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async deleteWorkspaceEntry(name) {
      if (!name) return;
      try {
        const res = await this.api('/api/workspace/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: this.workspace.path, name }),
        });
        this.showToast(res.message);
        await this.loadWorkspace(this.workspace.path);
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async zipWorkspaceFolder(name = '') {
      try {
        const res = await this.api('/api/workspace/zip', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: this.workspace.path, name }),
        });
        this.showToast(res.message, !res.ok);
        await this.loadArchiveStatus();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async uploadChunkedFiles(fileList) {
      const files = Array.from(fileList || []);
      if (!files.length) return;
      this.workspace.chunkBusy = true;
      this.workspace.chunkPercent = 0;
      const chunkSize = 4 * 1024 * 1024;
      const dest = this.workspace.path || 'ComfyUI/input';

      const reqRetry = async (url, options, retries = 5) => {
        let lastErr;
        for (let attempt = 0; attempt < retries; attempt++) {
          try {
            const resp = await fetch(url, options);
            if (!resp.ok) {
              let msg = `HTTP ${resp.status}`;
              try { msg = (await resp.json()).detail || msg; } catch (_) {}
              throw new Error(msg);
            }
            return await resp.json();
          } catch (err) {
            lastErr = err;
            if (attempt + 1 < retries) await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
          }
        }
        throw lastErr;
      };

      try {
        for (const file of files) {
          this.workspace.chunkStatus = `Подготовка: ${file.name}`;
          const started = await reqRetry('/chunk-upload/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Upload-Token': this.chunkUploadToken },
            body: JSON.stringify({ name: file.name, size: file.size, destination: dest }),
          });
          const total = Math.ceil(file.size / chunkSize);
          for (let index = 0; index < total; index++) {
            const begin = index * chunkSize;
            const chunk = file.slice(begin, Math.min(begin + chunkSize, file.size));
            await reqRetry(`/chunk-upload/chunk/${started.upload_id}/${index}`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/octet-stream', 'X-Upload-Token': this.chunkUploadToken },
              body: chunk,
            });
            const pct = Math.round((Math.min(begin + chunk.size, file.size) / file.size) * 100);
            this.workspace.chunkPercent = pct;
            this.workspace.chunkStatus = `${file.name}: ${pct}% (${index + 1}/${total})`;
          }
          const finished = await reqRetry(`/chunk-upload/finish/${started.upload_id}`, {
            method: 'POST',
            headers: { 'X-Upload-Token': this.chunkUploadToken },
          });
          this.workspace.chunkPercent = 100;
          this.workspace.chunkStatus = `Готово: ${finished.path}`;
          this.showToast(`Загружен файл: ${file.name}`);
        }
        await this.loadWorkspace(this.workspace.path);
      } catch (e) {
        this.workspace.chunkStatus = `Ошибка: ${e.message}`;
        this.showToast(e.message, true);
      } finally {
        this.workspace.chunkBusy = false;
      }
    },

    async runTerminalCommand() {
      if (!this.workspace.termCmd.trim()) return;
      try {
        const res = await this.api('/api/workspace/terminal', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: this.workspace.path, command: this.workspace.termCmd }),
        });
        this.workspace.termOut = res.output;
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    // Extensions
    async installCustomNode() {
      try {
        const res = await this.api('/api/nodes/install', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url: this.nodes.repoUrl }),
        });
        this.showToast(res.message, !res.ok);
        await this.loadNodeLogs();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async installPresetNode(preset) {
      try {
        const res = await this.api('/api/nodes/preset', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ preset }),
        });
        this.showToast(res.message, !res.ok);
        await this.loadNodeLogs();
      } catch (e) {
        this.showToast(e.message, true);
      }
    },

    async loadNodeLogs() {
      const data = await this.api('/api/nodes/logs');
      this.nodes.logs = data.logs || '';
    },

    async copyText(text, label = 'Скопировано') {
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        this.showToast(label);
      } catch (_) {
        this.showToast('Не удалось скопировать в буфер', true);
      }
    },
  };
}
