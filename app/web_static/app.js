/* Management page of the Anniversary Notifier: events CRUD and push settings. */
(function () {
  'use strict';

  const { createApp } = Vue;
  const { ElMessage } = ElementPlus;

  const TYPE_LABELS = { anniversary: '纪念日', birthday: '生日', countdown: '倒计时' };
  const CALENDAR_LABELS = { solar: '公历', lunar: '农历' };
  const CHANNEL_LABELS = { wxpusher: '微信（WxPusher）', email: '邮件', bark: 'Bark', qq_bot: 'QQ 机器人（OneBot）', qq_official: 'QQ 官方机器人', wechat_test: '微信测试号' };
  const BUILTIN_LABELS = { holidays: '法定节假日', solar_terms: '二十四节气', traditional: '传统节日', modern: '现代节日' };
  const BUILTIN_EXAMPLES = {
    holidays: '元旦、春节、清明、劳动节、端午、中秋、国庆',
    solar_terms: '立春、惊蛰、清明、夏至、冬至等（清明归在法定节假日）',
    traditional: '除夕、元宵、七夕、重阳、腊八、小年',
    modern: '情人节、母亲节、父亲节、儿童节、教师节、圣诞、618、双11、感恩节',
  };
  const BUILTIN_DEFAULT_DAYS = { holidays: '1, 0', solar_terms: '0', traditional: '1, 0', modern: '3, 0' };

  async function request(url, options) {
    const response = await fetch(url, { headers: { 'Content-Type': 'application/json' }, ...options });
    let data = {};
    try {
      data = await response.json();
    } catch (err) {
      data = {};
    }
    if (!response.ok) {
      throw new Error(data.error || '请求失败（HTTP ' + response.status + '）');
    }
    return data;
  }

  const post = (url, body) => request(url, { method: 'POST', body: JSON.stringify(body || {}) });

  const linesToText = (value) => (Array.isArray(value) ? value.join('\n') : value == null ? '' : String(value));

  function emptyForm() {
    return {
      original_id: '',
      event_id: '',
      name: '',
      type: 'anniversary',
      calendar: 'solar',
      is_leap_month: false,
      date: '',
      remind_days: '7, 3, 1, 0',
      milestone_days: '',
      note: '',
      enabled: true,
    };
  }

  // Form model for /api/settings: lists become textarea text, booleans are plain flags.
  function settingsModel(data) {
    const schedule = (data && data.schedule) || {};
    const notifiers = (data && data.notifiers) || {};
    const wx = notifiers.wxpusher || {};
    const mail = notifiers.email || {};
    const bark = notifiers.bark || {};
    const qq = notifiers.qq_bot || {};
    const qqo = notifiers.qq_official || {};
    const wxt = notifiers.wechat_test || {};
    const weather = (data && data.weather) || {};
    const builtin = (data && data.builtin_events) || {};
    const builtinModel = {};
    Object.keys(BUILTIN_LABELS).forEach((key) => {
      const cat = builtin[key] || {};
      builtinModel[key] = {
        enabled: !!cat.enabled,
        remind_days_text: Array.isArray(cat.remind_days) ? cat.remind_days.join(', ') : String(cat.remind_days || BUILTIN_DEFAULT_DAYS[key]),
      };
    });
    return {
      weather: {
        enabled: !!weather.enabled,
        api_host: weather.api_host || '',
        api_key: weather.api_key || '',
        locations: linesToText(weather.locations),
        send_daily: weather.send_daily !== false,
        append_to_reminders: weather.append_to_reminders !== false,
      },
      builtin_events: builtinModel,
      schedule: {
        push_time: schedule.push_time || '08:30',
        builtin_push_time: schedule.builtin_push_time || '08:00',
        timezone: schedule.timezone || 'Asia/Shanghai',
        run_on_startup: schedule.run_on_startup !== false,
        birthday_midnight_burst: schedule.birthday_midnight_burst !== false,
        default_remind_days: Array.isArray(schedule.default_remind_days)
          ? schedule.default_remind_days.join(', ')
          : String(schedule.default_remind_days || ''),
      },
      notifiers: {
        wxpusher: {
          enabled: !!wx.enabled,
          app_token: wx.app_token || '',
          uids: linesToText(wx.uids),
          topic_ids: linesToText(wx.topic_ids),
          content_type: Number(wx.content_type || 1),
          api_url: wx.api_url || '',
        },
        email: {
          enabled: !!mail.enabled,
          smtp_host: mail.smtp_host || '',
          smtp_port: Number(mail.smtp_port || 465),
          security: mail.use_ssl === false ? (mail.use_tls ? 'tls' : 'none') : 'ssl',
          username: mail.username || '',
          password: mail.password || '',
          sender: mail.sender || '',
          sender_name: mail.sender_name || '',
          receivers: linesToText(mail.receivers),
        },
        bark: {
          enabled: !!bark.enabled,
          server_url: bark.server_url || 'https://api.day.app',
          device_keys: linesToText(bark.device_keys),
          group: bark.group || '',
          sound: bark.sound || '',
        },
        qq_bot: {
          enabled: !!qq.enabled,
          mode: qq.mode || 'forward',
          ws_url: qq.ws_url || '',
          listen_host: qq.listen_host || '0.0.0.0',
          listen_port: Number(qq.listen_port || 8088),
          access_token: qq.access_token || '',
          user_ids: linesToText(qq.user_ids),
          group_ids: linesToText(qq.group_ids),
        },
        qq_official: {
          enabled: !!qqo.enabled,
          app_id: qqo.app_id || '',
          app_secret: qqo.app_secret || '',
          user_openids: linesToText(qqo.user_openids),
          group_openids: linesToText(qqo.group_openids),
          auto_reply: qqo.auto_reply !== false,
        },
        wechat_test: {
          enabled: !!wxt.enabled,
          app_id: wxt.app_id || '',
          app_secret: wxt.app_secret || '',
          template_id: wxt.template_id || '',
          openids: linesToText(wxt.openids),
        },
      },
    };
  }

  function validateDate(form, value, callback) {
    const text = String(value || '').trim();
    const full = /^\d{4}-\d{1,2}-\d{1,2}$/.test(text);
    if (!full && !/^\d{1,2}-\d{1,2}$/.test(text)) {
      return callback(new Error('格式应为 2027-05-01 或 05-20'));
    }
    if (form.type === 'countdown' && !full) {
      return callback(new Error('倒计时必须写完整日期，如 2027-05-01'));
    }
    return callback();
  }

  function validateIntList(value, callback) {
    const text = String(value || '').replace(/，/g, ',').trim();
    if (!text) {
      return callback();
    }
    const invalid = text.split(',').map((s) => s.trim()).filter((s) => s && !/^\d+$/.test(s));
    return invalid.length ? callback(new Error('请填 0 或正整数，用逗号分隔')) : callback();
  }

  createApp({
    data() {
      const form = () => this.form;
      return {
        tab: window.location.hash === '#settings' ? 'settings' : 'events',
        typeLabels: TYPE_LABELS,
        channelLabels: CHANNEL_LABELS,
        events: [],
        eventsLoading: false,
        settings: settingsModel(null),
        settingsLoading: false,
        openPanels: ['schedule'],
        saving: false,
        testing: false,
        testResult: null,
        qqOfficial: { contacts: [], status: {}, binding_code: null, bindings: [], loading: false, generating: false },
        weatherTesting: false,
        weatherResult: '',
        isNarrow: window.innerWidth <= 720, // drives the fullscreen event dialog on phones
        builtinLabels: BUILTIN_LABELS,
        builtinExamples: BUILTIN_EXAMPLES,
        seenBindingSeq: null,
        pageLoadedAt: Date.now(),
        qqTimer: null,
        dialog: { visible: false, editing: false, saving: false },
        form: emptyForm(),
        rules: {
          event_id: [
            { required: true, message: '请填写事件 ID', trigger: 'blur' },
            { pattern: /^[A-Za-z0-9_-]+$/, message: '只能包含字母、数字、下划线和短横线', trigger: 'blur' },
          ],
          name: [{ required: true, message: '请填写名称', trigger: 'blur' }],
          date: [
            { required: true, message: '请填写日期', trigger: 'blur' },
            { validator: (rule, value, callback) => validateDate(form(), value, callback), trigger: 'blur' },
          ],
          remind_days: [{ validator: (rule, value, callback) => validateIntList(value, callback), trigger: 'blur' }],
          milestone_days: [{ validator: (rule, value, callback) => validateIntList(value, callback), trigger: 'blur' }],
        },
      };
    },
    watch: {
      tab(value) {
        window.history.replaceState(null, '', value === 'settings' ? '#settings' : '#events');
        if (value === 'settings') {
          this.loadQqOfficial(true);
        }
      },
    },
    computed: {
      qqStatusText() {
        const status = this.qqOfficial.status || {};
        if (status.state === 'online') {
          return '已连接' + (status.since ? '（' + status.since + ' 起）' : '');
        }
        if (status.state === 'connecting') {
          return '正在连接…';
        }
        if (status.state === 'identifying') {
          return '正在鉴权…';
        }
        if (status.state === 'error') {
          return '连接失败，会自动重试：' + (status.detail || '未知错误');
        }
        return this.settings.notifiers.qq_official.enabled ? '未连接，保存设置后开始连接' : '未启用';
      },
      bindingCodeText() {
        const code = this.qqOfficial.binding_code && this.qqOfficial.binding_code.code;
        return code ? code.replace(/(.{3})(.+)/, '$1 $2') : '';
      },
      builtinEnabledCount() {
        return Object.values(this.settings.builtin_events).filter((cat) => cat.enabled).length;
      },
    },
    mounted() {
      this.loadEvents();
      this.loadSettings();
      if (this.tab === 'settings') {
        this.loadQqOfficial(true); // the tab watcher doesn't fire when the page opens straight onto the tab
      }
      window.addEventListener('resize', this.onResize);
      // Gateway status, newly discovered openids and completed bindings change without any action here;
      // while a binding code is out, the owner is waiting for the result, so poll more often.
      let ticks = 0;
      this.qqTimer = setInterval(() => {
        ticks += 1;
        if (this.tab === 'settings' && (this.qqOfficial.binding_code || ticks % 5 === 0)) {
          this.loadQqOfficial(true);
        }
      }, 3000);
    },
    beforeUnmount() {
      clearInterval(this.qqTimer);
      window.removeEventListener('resize', this.onResize);
    },
    methods: {
      onResize() {
        this.isNarrow = window.innerWidth <= 720;
      },
      async loadEvents() {
        this.eventsLoading = true;
        try {
          const data = await request('api/events');
          this.events = (data.events || []).map((event) => ({ ...event, enabled: event.enabled !== false }));
        } catch (err) {
          ElMessage.error('读取事件失败：' + err.message);
        } finally {
          this.eventsLoading = false;
        }
      },
      async loadSettings() {
        this.settingsLoading = true;
        try {
          const data = await request('api/settings');
          this.settings = settingsModel(data.settings);
          if (this.settings.notifiers.qq_official.enabled && !this.openPanels.includes('qq_official')) {
            this.openPanels.push('qq_official');
          }
          // A binding that landed while the settings were being read must not be overwritten by them.
          this.freshBindings().forEach((item) => this.useContact({ kind: item.kind, openid: item.openid }, true));
        } catch (err) {
          ElMessage.error('读取推送设置失败：' + err.message);
        } finally {
          this.settingsLoading = false;
        }
      },
      calendarLabel(row) {
        const label = CALENDAR_LABELS[row.calendar] || row.calendar || '公历';
        return row.is_leap_month ? label + '（闰月）' : label;
      },
      countdownText(row) {
        if (row.days_until > 0) {
          return '还有 ' + row.days_until + ' 天';
        }
        return row.days_until === 0 ? '就是今天' : '已过去 ' + -row.days_until + ' 天';
      },
      // The positive numbers: how long an anniversary has lasted, how old someone is now.
      progressText(row) {
        if (row.type === 'birthday' && row.age_now !== null && row.age_now !== undefined) {
          return row.days_until === 0 ? '今天 ' + row.age_now + ' 岁生日' : '现 ' + row.age_now + ' 岁';
        }
        if (row.type === 'anniversary' && row.elapsed_days !== null && row.elapsed_days !== undefined) {
          return '已 ' + row.elapsed_days + ' 天';
        }
        return '';
      },
      nextText(row) {
        if (row.next_date === row.date || !row.next_date) {
          return '';
        }
        let label = row.next_date;
        if (row.years_next) {
          label += row.type === 'anniversary' ? '（' + row.years_next + ' 周年）' : '（' + row.years_next + ' 岁）';
        }
        return '下次 ' + label;
      },
      remindText(row) {
        if (!row.remind_days) {
          return '默认设置';
        }
        return row.remind_days.length ? '提前 ' + row.remind_days.join('、') + ' 天' : '不提醒';
      },
      async loadQqOfficial(silent) {
        this.qqOfficial.loading = !silent;
        try {
          const data = await request('api/qq-official');
          this.qqOfficial.contacts = data.contacts || [];
          this.qqOfficial.status = data.status || {};
          this.qqOfficial.binding_code = data.binding_code || null;
          this.qqOfficial.bindings = data.bindings || [];
          this.reportBindings(this.qqOfficial.bindings);
        } catch (err) {
          if (!silent) {
            ElMessage.error('读取失败：' + err.message);
          }
        } finally {
          this.qqOfficial.loading = false;
        }
      },
      // The bot may bind a receiver while this page is open or loading. Announce new bindings, keep the
      // form in step (a later "保存设置" must not drop them), and never resurrect an old one the owner removed.
      freshBindings() {
        const since = this.pageLoadedAt - 30000; // a little slack for clock differences
        return (this.qqOfficial.bindings || []).filter((item) => new Date(item.time.replace(' ', 'T')).getTime() >= since);
      },
      reportBindings(bindings) {
        if (this.seenBindingSeq === null) {
          this.seenBindingSeq = bindings.length ? bindings[0].seq : 0;
          // Nothing to announce on the first read, except a binding that landed while this page was still loading.
          this.freshBindings().forEach((item) => this.useContact({ kind: item.kind, openid: item.openid }, true));
          return;
        }
        const fresh = bindings.filter((item) => item.seq > this.seenBindingSeq).reverse();
        if (!fresh.length) {
          return;
        }
        this.seenBindingSeq = bindings[0].seq;
        fresh.forEach((item) => {
          ElMessage.success('绑定成功：' + (item.kind === 'group' ? '群聊 ' : '单聊 ') + (item.name || item.openid));
          this.useContact({ kind: item.kind, openid: item.openid }, true);
        });
      },
      async generateBindingCode(force) {
        this.qqOfficial.generating = true;
        try {
          const data = await post('api/qq-binding-code', { force: !!force });
          this.qqOfficial.binding_code = data.binding_code;
        } catch (err) {
          ElMessage.error(err.message);
        } finally {
          this.qqOfficial.generating = false;
        }
      },
      async copyBindingCode() {
        const code = this.qqOfficial.binding_code && this.qqOfficial.binding_code.code;
        if (!code) {
          return;
        }
        try {
          if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(code);
          } else { // plain-http access from another device: the clipboard API isn't available there
            const helper = document.createElement('textarea');
            helper.value = code;
            helper.style.position = 'fixed';
            helper.style.opacity = '0';
            document.body.appendChild(helper);
            helper.select();
            document.execCommand('copy');
            document.body.removeChild(helper);
          }
          ElMessage.success('绑定码已复制');
        } catch (err) {
          ElMessage.error('复制失败，请选中绑定码手动复制');
        }
      },
      isReceiver(row) {
        const channel = this.settings.notifiers.qq_official;
        const field = row.kind === 'group' ? 'group_openids' : 'user_openids';
        return channel[field].split(/[\s,，]+/).filter(Boolean).includes(row.openid);
      },
      useContact(row, quiet) {
        const channel = this.settings.notifiers.qq_official;
        const field = row.kind === 'group' ? 'group_openids' : 'user_openids';
        if (!this.isReceiver(row)) {
          channel[field] = (channel[field].trim() ? channel[field].trim() + '\n' : '') + row.openid;
        }
        channel.enabled = true;
        if (!quiet) {
          ElMessage.success('已填入接收人，点“保存设置”生效');
        }
      },
      openCreate() {
        this.form = emptyForm();
        this.dialog.editing = false;
        this.dialog.visible = true;
        this.$nextTick(() => this.$refs.eventFormRef && this.$refs.eventFormRef.clearValidate());
      },
      openEdit(row) {
        this.form = {
          original_id: row.id,
          event_id: row.id,
          name: row.name || '',
          type: row.type || 'anniversary',
          calendar: row.calendar || 'solar',
          is_leap_month: !!row.is_leap_month,
          date: row.date || '',
          remind_days: Array.isArray(row.remind_days) ? row.remind_days.join(', ') : '',
          milestone_days: (row.milestone_days || []).join(', '),
          note: row.note || '',
          enabled: row.enabled,
        };
        this.dialog.editing = true;
        this.dialog.visible = true;
        this.$nextTick(() => this.$refs.eventFormRef && this.$refs.eventFormRef.clearValidate());
      },
      async submitEvent() {
        const valid = await this.$refs.eventFormRef.validate().catch(() => false);
        if (!valid) {
          return;
        }
        this.dialog.saving = true;
        try {
          await post('api/events', {
            original_id: this.dialog.editing ? this.form.original_id : '',
            event_id: this.form.event_id,
            name: this.form.name,
            type: this.form.type,
            calendar: this.form.calendar,
            is_leap_month: this.form.is_leap_month,
            date: this.form.date,
            remind_days: this.form.remind_days,
            milestone_days: this.form.type === 'countdown' ? '' : this.form.milestone_days,
            note: this.form.note,
            enabled: this.form.enabled,
          });
          ElMessage.success('已保存');
          this.dialog.visible = false;
          await this.loadEvents();
        } catch (err) {
          ElMessage.error(err.message);
        } finally {
          this.dialog.saving = false;
        }
      },
      async toggleEnabled(row) {
        try {
          await post('api/events', {
            original_id: row.id,
            event_id: row.id,
            name: row.name,
            type: row.type,
            calendar: row.calendar,
            is_leap_month: !!row.is_leap_month,
            date: row.date,
            // send the stored list as-is so toggling never changes which days are reminders
            remind_days: row.remind_days === undefined ? '' : row.remind_days,
            milestone_days: row.milestone_days || [],
            note: row.note || '',
            enabled: row.enabled,
          });
          ElMessage.success(row.enabled ? '已启用' : '已停用');
        } catch (err) {
          row.enabled = !row.enabled;
          ElMessage.error(err.message);
        }
      },
      async removeEvent(row) {
        try {
          await request('api/events/' + encodeURIComponent(row.id), { method: 'DELETE', body: '{}' });
          ElMessage.success('已删除');
          await this.loadEvents();
        } catch (err) {
          ElMessage.error(err.message);
        }
      },
      async saveSettings(withTest) {
        this.saving = true;
        this.testResult = null;
        try {
          await post('api/settings', this.settingsPayload());
          if (!withTest) {
            ElMessage.success('设置已保存，下一次检查时生效');
            return;
          }
          this.testing = true;
          const data = await post('api/test-push');
          const result = data.result || { succeeded: [], failed: [] };
          this.testResult = [
            ...result.succeeded.map((channel) => ({ channel, ok: true })),
            ...result.failed.map((item) => ({ channel: item.channel, ok: false, error: item.error })),
          ];
        } catch (err) {
          ElMessage.error(err.message);
        } finally {
          this.saving = false;
          this.testing = false;
        }
      },
      // The form keeps remind days as editable text; the API expects that text under remind_days.
      settingsPayload() {
        const payload = { ...this.settings, builtin_events: {} };
        Object.entries(this.settings.builtin_events).forEach(([key, cat]) => {
          payload.builtin_events[key] = { enabled: cat.enabled, remind_days: cat.remind_days_text };
        });
        return payload;
      },
      async testWeather() {
        this.weatherTesting = true;
        try {
          await post('api/settings', this.settingsPayload());  // the test endpoint reads the saved config
          const data = await post('api/weather-test');
          this.weatherResult = data.block || '';
          ElMessage.success('天气获取成功');
        } catch (err) {
          this.weatherResult = '';
          ElMessage.error('天气获取失败：' + err.message);
        } finally {
          this.weatherTesting = false;
        }
      },
    },
  })
    .use(ElementPlus, { locale: ElementPlusLocaleZhCn })
    .mount('#app');
})();
