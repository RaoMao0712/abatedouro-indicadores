(() => {
    const windows = new Map();
    const layer = document.createElement('div');
    layer.className = 'floating-window-layer';
    const dock = document.createElement('div');
    dock.className = 'floating-window-dock';
    dock.setAttribute('role', 'group');
    dock.setAttribute('aria-label', 'Janelas minimizadas');
    layer.append(dock);
    document.body.append(layer);
    let sequence = 0;
    const viewport = window.visualViewport;
    const margin = 8;
    const step = 24;

    function updateViewport() {
        const root = document.documentElement;
        layer.style.left = `${viewport?.offsetLeft ?? 0}px`;
        layer.style.top = `${viewport?.offsetTop ?? 0}px`;
        layer.style.width = `${viewport?.width ?? root.clientWidth}px`;
        layer.style.height = `${viewport?.height ?? root.clientHeight}px`;
        windows.forEach(entry => entry.layout());
    }

    window.addEventListener('resize', updateViewport);
    viewport?.addEventListener('resize', updateViewport);
    viewport?.addEventListener('scroll', updateViewport);
    updateViewport();

    function button(text, label, className) {
        const control = document.createElement('button');
        control.type = 'button';
        control.textContent = text;
        control.setAttribute('aria-label', label);
        control.className = className;
        return control;
    }

    function raise(dialog) {
        const layers = [...windows.values()].map(entry => entry.dialog);
        layers.sort((a, b) => Number(a.style.zIndex) - Number(b.style.zIndex));
        layers.filter(layer => layer !== dialog).concat(dialog).forEach((layer, index) => {
            layer.style.zIndex = index;
            layer.toggleAttribute('data-front', layer === dialog);
        });
        dock.style.zIndex = layers.length;
    }

    function highlightTopWindow() {
        const next = [...windows.values()].map(entry => entry.dialog).filter(layer => layer.open)
            .sort((a, b) => Number(b.style.zIndex) - Number(a.style.zIndex))[0];
        if (next) raise(next);
        return next;
    }

    function position(dialog, x, y, slot = 0) {
        const maxX = layer.clientWidth - dialog.offsetWidth - margin;
        const maxY = layer.clientHeight - dialog.offsetHeight - margin;
        const offset = slot % 9;
        const stagger = offset <= 4 ? offset : 4 - offset;
        function cascade(limit) {
            const center = (margin + limit) / 2;
            return center + stagger * Math.min(step, Math.max(0, (limit - center) / 4));
        }
        dialog.style.left = `${Math.max(margin, Math.min(x ?? cascade(maxX), maxX))}px`;
        dialog.style.top = `${Math.max(margin, Math.min(y ?? cascade(maxY), maxY))}px`;
    }

    function enableDrag(header, dialog, move) {
        let drag;
        header.addEventListener('pointerdown', event => {
            if (event.target.closest('button') || event.button !== 0 || drag) return;
            const bounds = dialog.getBoundingClientRect();
            drag = {id: event.pointerId, x: event.clientX - bounds.left, y: event.clientY - bounds.top};
            header.setPointerCapture(drag.id);
        });
        header.addEventListener('pointermove', event => {
            if (drag?.id !== event.pointerId) return;
            const bounds = layer.getBoundingClientRect();
            move(event.clientX - drag.x - bounds.left, event.clientY - drag.y - bounds.top);
        });
        header.addEventListener('lostpointercapture', () => { drag = undefined; });
    }

    function open(trigger) {
        const url = trigger.dataset.floatingUrl;
        if (windows.has(url)) {
            windows.get(url).restore(trigger);
            return;
        }

        const title = trigger.dataset.floatingTitle;
        const dialog = document.createElement('dialog');
        dialog.className = 'floating-window';
        dialog.tabIndex = -1;
        const header = document.createElement('header');
        header.className = 'modal-correcao-cabecalho';
        const heading = document.createElement('h2');
        heading.id = `floating-window-${++sequence}`;
        heading.textContent = title;
        dialog.setAttribute('aria-labelledby', heading.id);
        const controls = document.createElement('div');
        controls.className = 'floating-window-controls';
        const minimize = button('−', `Minimizar ${title}`, 'modal-fechar');
        const close = button('×', `Fechar ${title}`, 'modal-fechar');
        const restore = button(title, `Restaurar ${title}`, 'botao-dre-exportar');
        const body = document.createElement('div');
        body.className = 'floating-window-body';
        const status = document.createElement('p');
        status.setAttribute('role', 'status');
        const content = document.createElement('div');
        body.append(status, content);
        controls.append(minimize, close);
        header.append(heading, controls);
        dialog.append(header, body);
        layer.append(dialog);
        const occupied = new Set([...windows.values()].map(entry => entry.slot));
        let slot = 0;
        while (occupied.has(slot)) slot++;

        const abort = new AbortController();
        let origin = trigger;
        let loaded = false;
        let loading = false;
        let moved = false;
        function layout() {
            if (!dialog.open) return;
            if (moved) position(dialog, dialog.offsetLeft, dialog.offsetTop);
            else position(dialog, undefined, undefined, slot);
        }
        const resize = new ResizeObserver(layout);
        resize.observe(dialog);

        async function load(message = '') {
            if (loading) return;
            loading = true;
            status.textContent = message || 'Carregando…';
            try {
                const response = await fetch(url, {signal: abort.signal});
                if (!response.ok || response.headers.get('X-Floating-Content') !== '1') throw new Error();
                content.innerHTML = await response.text();
                loaded = true;
                status.textContent = message;
            } catch {
                loaded = false;
                if (!abort.signal.aborted) status.textContent = (message + ' Não foi possível carregar a consulta. Selecione o item novamente para tentar de novo.').trim();
            } finally {
                loading = false;
            }
        }

        content.addEventListener('submit', async event => {
            const form = event.target;
            if (!form.matches('[data-floating-submit]')) return;
            event.preventDefault();
            if (form.dataset.pending) return;
            form.dataset.pending = '1';
            const submit = event.submitter || form.querySelector('button[type="submit"]');
            submit.disabled = true;
            status.textContent = 'Enviando…';
            try {
                const response = await fetch(form.action, {
                    method: form.method,
                    body: new FormData(form),
                    headers: {Accept: 'application/json'},
                });
                const {mensagem} = await response.json();
                status.textContent = mensagem;
                if (response.ok && !abort.signal.aborted) {
                    form.reset();
                    await load(mensagem);
                }
            } catch {
                status.textContent = 'Não foi possível confirmar o resultado da solicitação.';
            } finally {
                delete form.dataset.pending;
                submit.disabled = false;
            }
        });

        function show(source) {
            origin = source;
            restore.remove();
            // Set the non-modal open state before positioning, then focus without scrolling.
            dialog.open = true;
            raise(dialog);
            if (!loaded) load();
            layout();
            dialog.focus({preventScroll: true});
        }

        function dismiss() {
            const restoreFocus = dialog.contains(document.activeElement);
            abort.abort();
            resize.disconnect();
            dialog.remove();
            restore.remove();
            windows.delete(url);
            const next = highlightTopWindow();
            if (restoreFocus) (next || origin).focus({preventScroll: true});
        }

        windows.set(url, {dialog, slot, layout, restore: show});
        close.addEventListener('click', dismiss);
        dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
        dialog.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || event.defaultPrevented) return;
            event.preventDefault();
            dismiss();
        });
        minimize.addEventListener('click', () => {
            dialog.open = false;
            dialog.removeAttribute('data-front');
            highlightTopWindow();
            dock.append(restore);
            restore.focus({preventScroll: true});
        });
        restore.addEventListener('click', () => show(origin));
        dialog.addEventListener('pointerdown', () => raise(dialog));
        dialog.addEventListener('focusin', () => raise(dialog));
        enableDrag(header, dialog, (x, y) => {
            moved = true;
            position(dialog, x, y);
        });
        show(trigger);
    }

    document.addEventListener('click', event => {
        const trigger = event.target.closest('[data-floating-url]');
        if (trigger) open(trigger);
    });
})();
