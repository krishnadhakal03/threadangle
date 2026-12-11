const API_URL = (import.meta.env.VITE_API_URL || '') + '/api';

let token = null;

const parseResponseBody = async (response) => {
    const raw = await response.text();
    if (!raw) return null;

    try {
        return JSON.parse(raw);
    } catch {
        return raw;
    }
};

const resolveApiAssetUrl = (downloadPath) => {
    const base = import.meta.env.VITE_API_URL || '';
    if (!downloadPath) return '';
    return downloadPath.startsWith('http') ? downloadPath : `${base}${downloadPath}`;
};

export const setAuthToken = (newToken) => {
    token = newToken;
};

export const request = async (path, options = {}) => {
    const headers = {
        'Content-Type': 'application/json',
        ...options.headers,
    };

    if (token) {
        headers['Authorization'] = `Bearer ${token}`;
    }

    const response = await fetch(`${API_URL}${path}`, {
        ...options,
        headers,
    });

    if (response.status === 401) {
        // Handle unauthorized (redirect or clear session)
        window.dispatchEvent(new CustomEvent('auth-unauthorized'));
    }

    const data = await parseResponseBody(response);
    if (!response.ok) {
        const message = typeof data === 'string'
            ? data
            : (typeof data?.detail === 'object' ? data.detail?.message : data?.detail) || response.statusText || 'Something went wrong';
        const err = new Error(message);
        err.status = response.status;
        err.detail = typeof data === 'object' && data !== null ? data.detail : data;
        throw err;
    }

    return data;
};

export const api = {
    signup: (email, password) => request('/auth/signup', {
        method: 'POST',
        body: JSON.stringify({ email, password }),
    }),
    login: (email, password) => request('/auth/login', {
        method: 'POST',
        body: JSON.stringify({ email, password }),
    }),
    getMe: () => request('/auth/me'),
    getHistory: () => request('/generate/history'),
    createCheckout: (plan) => request(`/payments/create-checkout?plan=${plan}`, { method: 'POST' }),
    verifySession: (sessionId) => request(`/payments/verify-session?session_id=${sessionId}`, { method: 'POST' }),
    getPortal: () => request('/payments/portal', { method: 'POST' }),
    generate: (payload) => request('/generate/', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    generateFreeVideo: (payload) => request('/generate/video/free', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    generateVideoPlan: (payload) => request('/generate/video/plan', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    getVideoMode: () => request('/generate/video/mode'),
    generateVideoPreview: (payload) => request('/generate/video/preview', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    generateVideoFromPreview: (payload, idempotencyKey) => request('/generate/video/generate-from-preview', {
        method: 'POST',
        body: JSON.stringify(payload),
        // Phase 2: the Runway preview path is DISABLED (quarantined) —
        // the server now answers 410 for any non-stock scene. Stock-only
        // previews still render here; AI-hero scenes render via the
        // Shot Plan flow. The Idempotency-Key is still sent; only the
        // batch endpoint dedups on it server-side today (Gate 4 adds
        // server-side dedup to the new Shot Plan render endpoint).
        ...(idempotencyKey ? { headers: { 'Idempotency-Key': idempotencyKey } } : {}),
    }),
    regenerateSceneImage: (payload) => request('/generate/regenerate-scene-image', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    generateSportsMotionPreview: (payload) => request('/generate/sports/motion-preview', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    createSportsFinalStitch: async (formData) => {
        const headers = {};
        if (token) {
            headers['Authorization'] = `Bearer ${token}`;
        }

        const response = await fetch(`${API_URL}/generate/sports/final-stitch`, {
            method: 'POST',
            headers,
            body: formData,
        });

        const data = await parseResponseBody(response);
        if (!response.ok) {
            const message = typeof data === 'string'
                ? data
                : (typeof data?.detail === 'object' ? data.detail?.message : data?.detail) || response.statusText || 'Something went wrong';
            const err = new Error(message);
            err.status = response.status;
            err.detail = typeof data === 'object' && data !== null ? data.detail : data;
            throw err;
        }
        return data;
    },
    getCharacterPresets: () => request('/generate/video/characters/presets'),
    regenerateThumbnail: (payload) => request('/generate/regenerate-thumbnail', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    saveVideoEditorChanges: (payload) => request('/generate/video/editor/save', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    getVideoAnalytics: () => request('/generate/analytics'),
    getApiCredits: () => request('/generate/video/credits'),
    generateVideoBatch: (payload, idempotencyKey) => request('/generate/video/batch', {
        method: 'POST',
        body: JSON.stringify(payload),
        // Gate 6: a stable key per submission, so a double-click / retry
        // hits the server-side dedup (Gate 4) instead of a second batch.
        ...(idempotencyKey ? { headers: { 'Idempotency-Key': idempotencyKey } } : {}),
    }),
    getVideoBatchStatus: (batchId) => request(`/generate/video/batch/${encodeURIComponent(batchId)}`),
    // Gate 6: durable job status (Gate 4 jobs API) — the batch poller
    // in Dashboard.jsx reads this until the batch reaches a terminal state.
    getJobStatus: (jobId) => request(`/jobs/${encodeURIComponent(jobId)}`),
    // Phase 2 Gate 1 — creative flow, step 1: scored BodyTruth hooks.
    generateHooks: (payload) => request('/creative/hooks', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    getHookSet: (hookSetId) => request(`/creative/hooks/${encodeURIComponent(hookSetId)}`),
    pickHook: (hookSetId, payload) => request(`/creative/hooks/${encodeURIComponent(hookSetId)}/pick`, {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    // Phase 2 Gate 2 — script planner + TTS calibration.
    createCreativeScript: (payload) => request('/creative/script', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    getTtsCalibration: () => request('/creative/tts-calibration'),
    // Phase 2 Gate 3 — the full chain: hooks → script → story →
    // visuals → evidence → Shot Plan draft (persisted, Gate 4).
    createCreativePlan: (payload) => request('/creative/plan', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    // Phase 2 Gate 4 — editable Shot Plan: fetch, edit, reorder,
    // approve fallbacks, approve the plan, render (idempotent).
    getShotPlan: (shotPlanId) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}`),
    updateShotPlan: (shotPlanId, payload) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
    }),
    updateShotPlanScene: (shotPlanId, sceneId, payload) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/scenes/${encodeURIComponent(sceneId)}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
    }),
    moveShotPlanScene: (shotPlanId, sceneId, payload) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/scenes/${encodeURIComponent(sceneId)}/move`, {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    approveShotPlanFallback: (shotPlanId, sceneId) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/scenes/${encodeURIComponent(sceneId)}/approve-fallback`, {
        method: 'POST',
    }),
    // Issue #138 — upload the user's own clip for one scene (multipart;
    // no JSON Content-Type so the browser sets the boundary), then
    // approve it per scene before the plan can be approved.
    uploadShotPlanSceneClip: async (shotPlanId, sceneId, file, { trimStart, trimEnd } = {}) => {
        const form = new FormData();
        form.append('file', file);
        if (trimStart !== '' && trimStart != null) form.append('trim_start', String(trimStart));
        if (trimEnd !== '' && trimEnd != null) form.append('trim_end', String(trimEnd));
        const response = await fetch(`${API_URL}/creative/shot-plan/${encodeURIComponent(shotPlanId)}/scenes/${encodeURIComponent(sceneId)}/upload-clip`, {
            method: 'POST',
            headers: token ? { Authorization: `Bearer ${token}` } : {},
            body: form,
        });
        if (response.status === 401) window.dispatchEvent(new CustomEvent('auth-unauthorized'));
        const data = await parseResponseBody(response);
        if (!response.ok) {
            const err = new Error((typeof data === 'string' ? data : data?.detail) || 'Upload failed');
            err.status = response.status;
            throw err;
        }
        return data;
    },
    approveShotPlanUpload: (shotPlanId, sceneId) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/scenes/${encodeURIComponent(sceneId)}/approve-upload`, {
        method: 'POST',
    }),
    // Issue #143: acknowledgeNoHook=true records that the user chose to
    // render without a requested AI hook clip (otherwise the server 409s).
    approveShotPlan: (shotPlanId, { acknowledgeNoHook = false } = {}) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/approve`, {
        method: 'POST',
        ...(acknowledgeNoHook ? { body: JSON.stringify({ acknowledge_no_hook: true }) } : {}),
    }),
    renderShotPlan: (shotPlanId, idempotencyKey) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/render`, {
        method: 'POST',
        // The server REQUIRES an Idempotency-Key: a double-submit with
        // the same key returns the original job instead of a second
        // render (closes the Phase 1 gap for the new flow).
        ...(idempotencyKey ? { headers: { 'Idempotency-Key': idempotencyKey } } : {}),
    }),
    // Issue #145 — QA report (404 = no report yet), QA override (reason
    // required), and the QA-gated export bundle download.
    getShotPlanQaReport: (shotPlanId) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/qa-report`),
    overrideShotPlanQa: (shotPlanId, reason) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/qa-override`, {
        method: 'POST',
        body: JSON.stringify({ override_reason: reason }),
    }),
    downloadExportBundle: async (generationId) => {
        const response = await fetch(`${API_URL}/generate/video/${encodeURIComponent(generationId)}/export-bundle`, {
            headers: token ? { Authorization: `Bearer ${token}` } : {},
        });
        if (response.status === 401) window.dispatchEvent(new CustomEvent('auth-unauthorized'));
        if (!response.ok) {
            const data = await parseResponseBody(response);
            const detail = typeof data === 'object' && data !== null ? data.detail : data;
            const err = new Error((typeof detail === 'string' ? detail : detail?.message) || response.statusText || 'Export failed');
            err.status = response.status;
            err.detail = detail;
            throw err;
        }
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `threadangle-${generationId}-bundle.zip`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        return true;
    },
    getShotPlanStatus: (shotPlanId) => request(`/creative/shot-plan/${encodeURIComponent(shotPlanId)}/status`),
    getVideoHistory: () => request('/generate/video/history'),
    getVideoHistoryItem: (generationId) => request(`/generate/video/history/${encodeURIComponent(generationId)}`),
    deleteVideoHistoryItem: async (generationId) => {
        const encoded = encodeURIComponent(generationId);
        try {
            return await request(`/generate/video/${encoded}`, { method: 'DELETE' });
        } catch (err) {
            if (err?.status === 404) {
                return request(`/generate/video/history/${encoded}`, { method: 'DELETE' });
            }
            throw err;
        }
    },
    getVideoProgress: (generationId) => request(`/generate/video/progress/${encodeURIComponent(generationId)}`),
    getVideoDownloadUrl: (filename) => `${API_URL}/generate/video/download/${encodeURIComponent(filename)}`,
    getVideoAssetUrl: resolveApiAssetUrl,
    fetchVideoBlob: async (downloadPath) => {
        const headers = {};
        if (token) headers['Authorization'] = `Bearer ${token}`;

        const url = resolveApiAssetUrl(downloadPath);
        let response;
        try {
            response = await fetch(url, { headers });
        } catch (err) {
            const rawMessage = err?.message || '';
            const isFetchFailure = err instanceof TypeError || /failed to fetch/i.test(rawMessage);
            const message = isFetchFailure
                ? `Final video was generated, but browser preview failed for ${url || 'the generated video'}. This can happen with local HTTPS certificates, dev-server proxy issues, mixed frontend/backend protocols, or an unreachable backend. Use the direct download link or check backend download route.`
                : rawMessage || 'Unable to fetch video preview.';
            const previewErr = new Error(message);
            previewErr.cause = err;
            previewErr.url = url;
            throw previewErr;
        }

        if (!response.ok) {
            let message = 'Unable to fetch video file';
            try {
                const data = await response.json();
                message = (typeof data.detail === 'object' ? data.detail?.message : data.detail) || message;
            } catch {
                // ignore json parsing errors
            }
            throw new Error(message);
        }

        const blob = await response.blob();
        return { blobUrl: URL.createObjectURL(blob) };
    },
    saveEdit: (generationId, platform, editedContent) => request(`/generate/${generationId}/edit`, {
        method: 'PUT',
        body: JSON.stringify({ platform, edited_content: editedContent }),
    }),
    completeOnboarding: () => request('/auth/onboarding-complete', { method: 'PATCH' }),
    updateName: (name) => request('/auth/update-name', {
        method: 'PUT',
        body: JSON.stringify({ name }),
    }),
    changePassword: (current_password, new_password) => request('/auth/change-password', {
        method: 'PUT',
        body: JSON.stringify({ current_password, new_password }),
    }),
    deleteAccount: () => request('/auth/delete-account', { method: 'DELETE' }),
    forgotPassword: (email) => request('/auth/forgot-password', {
        method: 'POST',
        body: JSON.stringify({ email }),
    }),
    verifyResetToken: (token) => request(`/auth/verify-reset-token?token=${token}`),
    resetPassword: (token, newPassword) => request('/auth/reset-password', {
        method: 'POST',
        body: JSON.stringify({ token, new_password: newPassword }),
    }),
    submitContact: (payload) => request('/contact', {
        method: 'POST',
        body: JSON.stringify(payload),
    }),
    
    // CMS
    getCMSContent: (page) => request(`/cms/${page}`),
    updateCMSContent: (page, key, value, adminPassword) => request(`/cms/${page}/${key}`, {
        method: 'PUT',
        body: JSON.stringify({ content_value: value }),
        headers: { 'X-Admin-Password': adminPassword }
    }),
    getAllCMSAdmin: (adminPassword) => request('/cms/admin/all', {
        headers: { 'X-Admin-Password': adminPassword }
    }),

    // Blog
    getPosts: (category = null, tag = null, limit = 10, offset = 0) => {
        let url = `/blog/posts?limit=${limit}&offset=${offset}`;
        if (category) url += `&category=${encodeURIComponent(category)}`;
        if (tag) url += `&tag=${encodeURIComponent(tag)}`;
        return request(url);
    },
    getPost: (slug) => request(`/blog/posts/${slug}`),
    getRelatedPosts: (slug) => request(`/blog/posts/${slug}/related`),
    getCategories: () => request('/blog/categories'),
    getFeaturedPosts: () => request('/blog/featured'),

    // Admin
    getAdminStats: (adminPassword) => request('/admin/stats', {
        headers: { 'X-Admin-Password': adminPassword }
    }),
    getAdminUsers: (adminPassword, search = '', limit = 100, offset = 0) => request(
        `/admin/users?limit=${limit}&offset=${offset}${search ? `&search=${encodeURIComponent(search)}` : ''}`,
        { headers: { 'X-Admin-Password': adminPassword } }
    ),
    updateAdminUser: (userId, data, adminPassword) => request(`/admin/users/${userId}`, {
        method: 'PUT',
        body: JSON.stringify(data),
        headers: { 'X-Admin-Password': adminPassword }
    }),
    resetUserUsage: (userId, adminPassword) => request(`/admin/users/${userId}/reset-usage`, {
        method: 'POST',
        headers: { 'X-Admin-Password': adminPassword }
    }),
    sendAdminTestEmail: (adminPassword, toEmail) => request('/admin/email/test', {
        method: 'POST',
        body: JSON.stringify({ to_email: toEmail || null }),
        headers: { 'X-Admin-Password': adminPassword }
    }),
    createBlogPost: (payload, adminPassword) => request('/blog/admin/posts', {
        method: 'POST',
        body: JSON.stringify(payload),
        headers: { 'X-Admin-Password': adminPassword }
    }),
    updateBlogPost: (id, payload, adminPassword) => request(`/blog/admin/posts/${id}`, {
        method: 'PUT',
        body: JSON.stringify(payload),
        headers: { 'X-Admin-Password': adminPassword }
    }),
    deleteBlogPost: (id, adminPassword) => request(`/blog/admin/posts/${id}`, {
        method: 'DELETE',
        headers: { 'X-Admin-Password': adminPassword }
    }),
    getNewsletterCount: (adminPassword) => request('/admin/newsletter/count', {
        headers: { 'X-Admin-Password': adminPassword }
    }),
    
    // Onboarding personalization
    saveNiche: (niches) => request('/auth/save-niche', {
        method: 'POST',
        body: JSON.stringify({ niche_tags: niches }),
    }),
    saveVoiceSamples: (data) => request('/auth/save-voice-samples', {
        method: 'POST',
        body: JSON.stringify(data),
    }),
    submitBugReport: (data) => request('/contact/bug-report', {
        method: 'POST',
        body: JSON.stringify(data),
    }),

    // Generic request method for other endpoints
    request: (path, options = {}) => request(path, options),
};

export default api;
