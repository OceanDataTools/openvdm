/**
 * Tests for the chart scripts footer.php loads (#720): each file exists in
 * node_modules or the template (as its .dist for a site's own copy), they
 * load together in a page in that order, Chart.js has its time adapter and
 * the zoom plugin registered, and the time axis's label formats give what
 * the charts mean.
 */

import assert from 'node:assert/strict';
import {existsSync, readFileSync} from 'node:fs';
import {fileURLToPath} from 'node:url';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';

const WWW = fileURLToPath(new URL('../../', import.meta.url));
const FOOTER = readFileSync(`${WWW}app/templates/default/footer.php`, 'utf8');

/**
 * The files footer.php loads for one of its $jsFile names, as paths in www/.
 *
 * @param {string} name e.g. 'charts' or 'charts-zoom'
 * @returns {string[]} the paths, in the order footer.php loads them
 */
function footerScripts(name) {
    const branch = FOOTER.split(`$jsFile === '${name}')`)[1].split('} else')[0];
    return [...branch.matchAll(/(DIR|Url::templatePath\(\)) \. ["']([^"']+)["']/g)].map(
        ([, base, path]) => (base === 'DIR' ? path : `app/templates/default/${path}`));
}

/**
 * The file to test for a path footer.php loads: its .dist for a file a site
 * makes from one (chartColors.js, copied by post_composer.sh and not in git).
 *
 * @param {string} path a path in www/
 * @returns {string} the path, or its .dist
 */
function shipped(path) {
    return existsSync(`${WWW}${path}.dist`) ? `${path}.dist` : path;
}

const SCRIPTS = [...footerScripts('charts'), ...footerScripts('charts-zoom')].map(shipped);

/** A page with the chart scripts loaded, as the dashboard and lowering pages load them. */
function chartPage() {
    const dom = new JSDOM('<!DOCTYPE html><html><body><canvas id="c"></canvas></body></html>',
        {runScripts: 'outside-only'});
    for (const path of SCRIPTS) {
        dom.window.eval(readFileSync(`${WWW}${path}`, 'utf8'));
    }
    return dom.window;
}

test('footer.php lists the chart scripts, and each exists', () => {
    assert.ok(SCRIPTS.some((path) => path.startsWith('node_modules/chart.js/')), SCRIPTS.join(', '));
    assert.ok(SCRIPTS.some((path) => path.startsWith('node_modules/chartjs-plugin-zoom/')), SCRIPTS.join(', '));
    for (const path of SCRIPTS) {
        assert.ok(existsSync(`${WWW}${path}`), `${path} doesn't exist`);
    }
});

test('the chart scripts load together, with the time adapter and the zoom plugin', () => {
    const window = chartPage();
    const installed = JSON.parse(readFileSync(`${WWW}node_modules/chart.js/package.json`, 'utf8')).version;
    assert.equal(window.Chart.version, installed);
    assert.ok(window.Chart.registry.plugins.get('zoom'), 'the zoom plugin is registered');
    assert.equal(typeof window.openvdmProfileChartConfig, 'function');
    assert.equal(typeof window.openvdmInvertTimeChart, 'function');
});

test("the time axis's label formats (Luxon tokens)", () => {
    // 2026-12-08 12:34:56.789 UTC, formatted as the charts' x axis does (zone 0)
    const adapter = new (chartPage().Chart._adapters._date)({zone: 0});
    const time = Date.UTC(2026, 11, 8, 12, 34, 56, 789);
    for (const file of ['dataDashboardDefault.js', 'dataDashboardMain.js', 'lowering.js']) {
        const script = readFileSync(`${WWW}app/templates/default/js/${file}`, 'utf8');
        const formats = Object.fromEntries([...script.matchAll(/(millisecond|second|minute|day|month): '([^']+)'/g)]
            .map(([, unit, format]) => [unit, format]));
        assert.deepEqual(Object.fromEntries(Object.entries(formats).map(
            ([unit, format]) => [unit, adapter.format(time, format).trim()])), {
            millisecond: '12:34:56.789', second: '12:34:56', minute: '12:34', day: '12/08', month: '12/2026',
        }, file);
    }
});
