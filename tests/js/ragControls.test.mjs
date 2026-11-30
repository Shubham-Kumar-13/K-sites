import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { parseHTML } from 'linkedom';
import { ROOT } from './helpers.mjs';

const source = fs.readFileSync(`${ROOT}/webapp/static/js/main.js`, 'utf8');

function setup() {
    const controls = `
        <input id="user_email"><input id="organism" value="9606"><input id="taxid" value="9606">
        <input id="go_term" value="GO:0006281"><input id="go_term_name" value="DNA repair">
        <input id="max_genes" value="10"><input id="max_pleiotropy" value="5">
        <select id="evidence_filter"><option value="experimental" selected>Experimental</option></select>
        <select id="knockout_context"><option value="auto" selected>Auto</option></select>
        <input type="checkbox" class="database-checkbox" value="quickgo" checked>
        <div id="databaseContainer"></div>
        <input type="checkbox" id="predict_phenotypes">
        <span id="ragBrainIcon"></span>
        <div id="ragModeSection" class="ks-hide"></div>
        <label data-rag-mode="fast"><input type="radio" name="rag_mode" value="fast" checked></label>
        <label data-rag-mode="in_depth"><input type="radio" name="rag_mode" value="in_depth"></label>
        <b id="dockOrg"></b><b id="dockGo"></b><span id="dockDb"></span><b id="dockN"></b>
        <b id="dockP"></b><span id="dockRag"></span>
    `;
    const { document, window } = parseHTML(`<html><body>${controls}</body></html>`);
    const context = vm.createContext({ window, document, console, URLSearchParams, setTimeout, clearTimeout });
    vm.runInContext(source, context);
    context.checkGeneCount = async () => {};
    return { context, document, window };
}

test('RAG toggle reveals exactly one mode and updates the submitted payload and dock', async () => {
    const { context, document, window } = setup();
    vm.runInContext('initializeEventListeners()', context);
    const toggle = document.getElementById('predict_phenotypes');
    const section = document.getElementById('ragModeSection');

    assert.equal(section.classList.contains('ks-hide'), true);
    toggle.checked = true;
    toggle.dispatchEvent(new window.Event('change'));
    assert.equal(section.classList.contains('ks-hide'), false);

    const deep = document.querySelector('input[name="rag_mode"][value="in_depth"]');
    const fast = document.querySelector('input[name="rag_mode"][value="fast"]');
    fast.checked = false;
    fast.removeAttribute('checked');
    deep.checked = true;
    deep.setAttribute('checked', '');
    deep.dispatchEvent(new window.Event('change'));

    assert.equal(vm.runInContext('selectedRagMode()', context), 'in_depth');
    const payload = vm.runInContext('collectFormData()', context);
    assert.equal(payload.rag_mode, 'in_depth');
    assert.equal(payload.predict_phenotypes, true);
    assert.equal('llm_api_key' in payload, false);
    assert.equal('llm_provider' in payload, false);
    assert.equal(document.getElementById('dockRag').textContent, 'RAG in-depth');
    assert.equal(document.querySelector('[data-rag-mode="in_depth"]').classList.contains('selected'), true);
    assert.equal(document.querySelector('[data-rag-mode="fast"]').classList.contains('selected'), false);

    toggle.checked = false;
    toggle.dispatchEvent(new window.Event('change'));
    assert.equal(section.classList.contains('ks-hide'), true);
    assert.equal(vm.runInContext('selectedRagMode()', context), 'off');
    assert.equal(document.getElementById('dockRag').textContent, 'RAG off');
});
