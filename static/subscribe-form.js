(() => {
    const forms = document.querySelectorAll('form[action="/subscribe"]');
    const pending = new WeakSet();
    const originalButtons = new WeakMap();

    async function countStage(stage) {
        try {
            await fetch('/api/subscribe-stage', {
                method: 'POST', body: stage, credentials: 'omit', mode: 'same-origin',
                keepalive: true, referrerPolicy: 'origin', redirect: 'error',
            });
        } catch (_error) {
            // Best effort only. Never retry a metric or interrupt signup.
        }
    }

    function restore(form) {
        (originalButtons.get(form) || []).forEach(([button, disabled]) => {
            button.disabled = disabled;
        });
        pending.delete(form);
    }

    forms.forEach((form) => {
        form.addEventListener('submit', async (event) => {
            event.preventDefault();
            if (pending.has(form)) return;
            pending.add(form);
            void countStage('submit_attempted');
            const buttons = Array.from(form.querySelectorAll('button[type="submit"], input[type="submit"]'));
            originalButtons.set(form, buttons.map((button) => [button, button.disabled]));
            buttons.forEach((button) => { button.disabled = true; });
            let status = form.querySelector('[data-subscribe-status]');
            if (!status) {
                status = document.createElement('p');
                status.setAttribute('data-subscribe-status', 'true');
                status.setAttribute('role', 'alert');
                form.appendChild(status);
            }
            status.textContent = 'Preparing your signup...';
            const controller = new AbortController();
            const timeout = setTimeout(() => controller.abort(), 6000);
            try {
                const response = await fetch('/api/subscribe-token', {
                    credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
                });
                if (!response.ok) throw new Error('Token refresh unavailable');
                const data = await response.json();
                if (typeof data.csrf_token !== 'string' || data.csrf_token.length < 16 || data.csrf_token.length > 512) {
                    throw new Error('Invalid token response');
                }
                const input = form.querySelector('input[name="csrf_token"]');
                if (!input) throw new Error('Missing token field');
                input.value = data.csrf_token;
                const loadedInput = form.querySelector('input[name="form_loaded_at"]');
                let loadedAt = Number(loadedInput && loadedInput.value);
                if (!loadedInput || !Number.isFinite(data.server_time) || data.server_time <= 0 ||
                    !Number.isFinite(data.minimum_seconds) || data.minimum_seconds < 0 || data.minimum_seconds > 4) {
                    throw new Error('Invalid signup timing response');
                }
                if (!Number.isFinite(loadedAt) || loadedAt <= 0 || loadedAt > data.server_time) {
                    loadedAt = data.server_time;
                    loadedInput.value = String(loadedAt);
                }
                const waitMs = Math.min(4000, Math.max(0, (loadedAt + data.minimum_seconds - data.server_time) * 1000));
                if (waitMs > 0) {
                    status.textContent = 'Finishing the security check...';
                    await new Promise((resolve) => setTimeout(resolve, waitMs + 150));
                }
                clearTimeout(timeout);
                if (form.querySelector('[data-subscribe-turnstile]')) {
                    if (!window.DailyAIWireTurnstile) throw new Error('Signup verification unavailable');
                    await window.DailyAIWireTurnstile.verify(form, status);
                }
                // Native submission avoids a second fetch that could duplicate an email send.
                HTMLFormElement.prototype.submit.call(form);
            } catch (_error) {
                void countStage('verification_failed');
                status.textContent = 'We could not complete the signup security check. Please try again, or reload this page. No signup email was sent.';
                restore(form);
            } finally {
                clearTimeout(timeout);
            }
        });
    });

    window.addEventListener('pageshow', () => forms.forEach(restore));
})();
