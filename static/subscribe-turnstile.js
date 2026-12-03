(() => {
    let loading;
    const widgets = new WeakMap();

    function load() {
        if (window.turnstile) return Promise.resolve(window.turnstile);
        if (loading) return loading;
        loading = new Promise((resolve, reject) => {
            const script = document.createElement('script');
            const timer = setTimeout(() => finish(new Error('Verification loading timed out')), 10000);
            function finish(error) {
                clearTimeout(timer);
                script.onload = null;
                script.onerror = null;
                if (error || !window.turnstile) {
                    script.remove();
                    loading = null;
                    reject(error || new Error('Verification unavailable'));
                } else resolve(window.turnstile);
            }
            script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
            script.async = true;
            script.onload = () => finish();
            script.onerror = () => finish(new Error('Verification could not load'));
            document.head.appendChild(script);
        });
        return loading;
    }

    window.DailyAIWireTurnstile = {
        async verify(form, status) {
            const slot = form.querySelector('[data-subscribe-turnstile]');
            if (!slot) return;
            status.textContent = 'Completing the signup security check...';
            const api = await load();
            const previous = widgets.get(form);
            if (previous !== undefined) api.remove(previous);
            return new Promise((resolve, reject) => {
                const timer = setTimeout(() => reject(new Error('Verification timed out')), 60000);
                function fail() {
                    clearTimeout(timer);
                    reject(new Error('Please retry verification'));
                    return true;
                }
                try {
                    const id = api.render(slot, {
                        sitekey: slot.dataset.sitekey,
                        action: 'newsletter_signup',
                        size: 'compact',
                        appearance: 'interaction-only',
                        callback(token) {
                            clearTimeout(timer);
                            if (typeof token !== 'string' || !token || token.length > 2048) {
                                reject(new Error('Invalid verification response'));
                            } else resolve();
                        },
                        'error-callback': fail,
                        'expired-callback': fail,
                        'timeout-callback': fail,
                    });
                    widgets.set(form, id);
                } catch (_error) {
                    fail();
                }
            });
        },
    };
})();
