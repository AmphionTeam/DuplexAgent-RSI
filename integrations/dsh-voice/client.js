window.__ModuleLoader__.load({
  id: '@local/duplexagent-dsh-voice',
  factory() {
    const seen = new Set();

    function raiseWindow() {
      try {
        window.focus();
      } catch {
        /* the page can still switch sessions */
      }
      if (!/electron/i.test(navigator.userAgent)) return;
      const frame = document.createElement('iframe');
      frame.style.display = 'none';
      frame.src = 'dsh://open';
      document.body.append(frame);
      setTimeout(() => frame.remove(), 1000);
    }

    function openSession(ctx, sessionId) {
      if (!sessionId || seen.has(sessionId)) return;
      seen.add(sessionId);
      try {
        ctx.get?.('uiWorkspace')?.openSession?.(sessionId);
      } catch (error) {
        console.warn('[duplexagent-dsh-voice] openSession failed', error);
      }
      raiseWindow();
    }

    return {
      inject: [],
      apply(ctx) {
        let timer = 0;
        const tick = async () => {
          try {
            const res = await fetch('/duplex-dsh/focus', { cache: 'no-store' });
            if (!res.ok) return;
            const body = await res.json();
            for (const row of body.sessions || []) openSession(ctx, row.sessionId);
          } catch {
            /* DSH is reloading, or the route is not up yet */
          }
        };
        timer = setInterval(tick, 400);
        tick();
        return () => clearInterval(timer);
      },
    };
  },
});
