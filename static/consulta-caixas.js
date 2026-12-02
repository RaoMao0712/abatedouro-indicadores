(() => {
    const section = document.querySelector('[data-consulta-caixas]');
    const form = section.querySelector('form');
    const results = section.querySelector('[data-resultados-caixas]');
    const status = section.querySelector('[data-status-caixas]');
    let pending;

    async function search(url) {
        pending?.abort();
        const request = new AbortController();
        pending = request;
        status.textContent = 'Pesquisando…';
        results.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(url, {
                headers: {'X-Caixas-Resultados': '1'},
                signal: request.signal,
            });
            if (response.headers.get('X-Caixas-Resultados') !== '1' ||
                (!response.ok && response.status !== 400)) throw new Error();
            const fragment = await response.text();
            if (request.signal.aborted) return;
            results.innerHTML = fragment;
            status.textContent = response.ok ? 'Resultados atualizados.' : '';
        } catch {
            if (!request.signal.aborted) status.textContent = 'Não foi possível atualizar a consulta. Tente novamente.';
        } finally {
            if (pending === request) {
                pending = undefined;
                results.removeAttribute('aria-busy');
            }
        }
    }

    form.addEventListener('submit', event => {
        event.preventDefault();
        const url = new URL(form.action);
        url.search = new URLSearchParams(new FormData(form)).toString();
        search(url);
    });

    section.addEventListener('click', event => {
        if (event.button || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
        const link = event.target.closest('a[data-limpar-caixas], [data-resultados-caixas] a[rel]');
        if (!link) return;
        event.preventDefault();
        if (link.hasAttribute('data-limpar-caixas')) {
            form.querySelectorAll('input:not([type=hidden])').forEach(input => { input.value = ''; });
        }
        search(link.href);
    });
})();
