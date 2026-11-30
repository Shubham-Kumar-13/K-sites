/**
 * Wires the in-browser backend to IndexedDB, fetch, Web Locks and static evidence files.
 * Server-side open-LLM phenotype prediction is not available in browser-only mode.
 */

import { HttpClient } from './http.js';
import { createEvidenceProvider } from './knockoutEvidence.js';
import { LocalBackend } from './localApi.js';
import { openStore } from './store.js';

export async function createBrowserBackend({ siteBase, keggBase, evidenceBase }) {
    const store = await openStore();
    const http = new HttpClient({ cache: store.httpCache });

    const backend = new LocalBackend({
        store,
        http,
        evidenceProvider: evidenceBase ? createEvidenceProvider(evidenceBase) : null,
        async loadOrganisms() {
            const response = await fetch(`${keggBase}organisms.json`);
            if (!response.ok) throw new Error(`organisms.json: HTTP ${response.status}`);
            return response.json();
        },
        getNcbiApiKey: () => '',
        locks: typeof navigator !== 'undefined' ? navigator.locks || null : null,
        now: () => Date.now(),
        newId: () => (globalThis.crypto && crypto.randomUUID ? crypto.randomUUID() : `job-${Date.now()}-${Math.random().toString(16).slice(2)}`),
    });
    return backend;
}
