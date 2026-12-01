function qwfvHealth() {
    const { name, version } = chrome.runtime.getManifest();
    return { id: chrome.runtime.id, name, version };
}
