(() => {
    const windows = new Map();
    const dock = document.createElement('div');
    dock.className = 'floating-window-dock';
    dock.setAttribute('role', 'group');
    dock.setAttribute('aria-label', 'Janelas minimizadas');
    document.body.append(dock);
    let sequence = 0;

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
            layer.style.zIndex = 70 + index;
            layer.toggleAttribute('data-front', layer === dialog);
        });
    }

    function highlightTopWindow() {
        const next = [...windows.values()].map(entry => entry.dialog).filter(layer => layer.open)
            .sort((a, b) => Number(b.style.zIndex) - Number(a.style.zIndex))[0];
        if (next) raise(next);
        return next;
    }

    function position(dialog, x, y) {
        dialog.style.left = `${Math.max(8, Math.min(x, document.documentElement.clientWidth - dialog.offsetWidth - 8))}px`;
        dialog.style.top = `${Math.max(8, Math.min(y, window.innerHeight - dialog.offsetHeight - 8))}px`;
    }

    function enableDrag(header, dialog) {
        let drag;
        header.addEventListener('pointerdown', event => {
            if (event.target.closest('button') || event.button !== 0 || drag) return;
            drag = {id: event.pointerId, x: event.clientX - dialog.offsetLeft, y: event.clientY - dialog.offsetTop};
            header.setPointerCapture(drag.id);
        });
        header.addEventListener('pointermove', event => {
            if (drag?.id === event.pointerId) position(dialog, event.clientX - drag.x, event.clientY - drag.y);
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
        document.body.append(dialog);

        const abort = new AbortController();
        let origin = trigger;
        let loaded = false;
        let loading = false;
        function reclamp() {
            if (dialog.open) position(dialog, dialog.offsetLeft, dialog.offsetTop);
        }
        const resize = new ResizeObserver(reclamp);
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
            if (!dialog.open) dialog.show();
            raise(dialog);
            reclamp();
            dialog.focus({preventScroll: true});
            if (!loaded) load();
        }

        function dismiss() {
            const restoreFocus = dialog.contains(document.activeElement);
            abort.abort();
            resize.disconnect();
            window.removeEventListener('resize', reclamp);
            dialog.remove();
            restore.remove();
            windows.delete(url);
            const next = highlightTopWindow();
            if (restoreFocus) (next || origin).focus({preventScroll: true});
        }

        windows.set(url, {dialog, restore: show});
        close.addEventListener('click', dismiss);
        dialog.addEventListener('cancel', event => { event.preventDefault(); dismiss(); });
        minimize.addEventListener('click', () => {
            dialog.close();
            dialog.removeAttribute('data-front');
            highlightTopWindow();
            dock.append(restore);
            restore.focus({preventScroll: true});
        });
        restore.addEventListener('click', () => show(origin));
        dialog.addEventListener('pointerdown', () => raise(dialog));
        dialog.addEventListener('focusin', () => raise(dialog));
        window.addEventListener('resize', reclamp);
        enableDrag(header, dialog);
        show(trigger);
        const offset = ((sequence - 1) % 9) * 24;
        position(dialog, 24 + offset, 72 + offset);
    }

    document.addEventListener('click', event => {
        const trigger = event.target.closest('[data-floating-url]');
        if (trigger) open(trigger);
    });
})();
