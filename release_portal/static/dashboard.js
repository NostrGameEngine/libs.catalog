async function refreshActivity() {
    if (document.hidden) return;
    const activity = document.querySelector("#activity");
    try {
        const result = await fetch(activity.dataset.statusUrl, {credentials: "omit", cache: "no-store"});
        if (!result.ok) return;
        const updated = new DOMParser().parseFromString(await result.text(), "text/html").querySelector("#activity");
        if (!updated || activity.contains(document.activeElement)) return;
        if (activity.dataset.manager === "yes" && activity.dataset.phase !== updated.dataset.phase) {
            window.location.reload();
            return;
        }
        updated.dataset.manager = activity.dataset.manager;
        if (activity.isEqualNode(updated)) return;
        activity.replaceWith(updated);
    } catch (_) {
        // Keep the last known status when the proxy or network is interrupted.
    }
}

setInterval(refreshActivity, 5000);
document.addEventListener("visibilitychange", refreshActivity);
