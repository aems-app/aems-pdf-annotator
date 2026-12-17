import { readFileSync } from 'node:fs';
import { expect, test } from '@playwright/test';

const css = readFileSync(new URL('../../src/annotator-ui.css', import.meta.url), 'utf8');
const script = readFileSync(new URL('../../src/pdf-preview-modal/overlay-renderer.js', import.meta.url), 'utf8');

async function mount(page, annotationCrud = true) {
    await page.setContent(`<div id="pdfGradedContainer">
        <div class="pdf-page-wrapper" data-page-num="1">
            <canvas class="pdf-page-canvas" width="600" height="800"></canvas>
            <div class="pdf-annotation-overlay"></div>
        </div>
    </div><button id="outside">Outside annotation</button>`);
    await page.addStyleTag({ content: css });
    await page.addStyleTag({ content: '.bi-check-circle-fill::before { content: "\u2713"; }' });
    await page.addScriptTag({ content: script });
    await page.evaluate(annotationCrud => {
        window.__pdfGradedViewer = { getViewportForPage: () => ({ width: 600, height: 800, scale: 1 }) };
        const renderer = window.PdfPreviewModalOverlayRenderer.createOverlayRenderer({
            capabilities: { annotationCrud },
            getAnnotationsData: () => ({ 0: [
                { xref: 1, type: 'Text', rect: [100, 160, 122, 182], icon: 'check', content: 'Check the sign' },
            ] }),
            helpers: {
                renderCompactInlineLabelContent: (label, _number, text) => { label.textContent = text; },
            },
        });
        renderer.renderPage(1, true);
    }, annotationCrud);
}

test('editor marker labels reveal on hover, focus, selection and editing', async ({ page }) => {
    await mount(page);
    const marker = page.locator('.annotation-marker');
    const label = marker.locator('.annotation-label');
    await expect(marker.locator('.annotation-marker-icon')).toBeVisible();
    await expect(label).toBeHidden();
    // Hidden labels still have a layout box for the positioning code.
    expect(await label.evaluate(element => element.getBoundingClientRect().width)).toBeGreaterThan(0);
    await expect(marker).toHaveAccessibleName('Check the sign');

    await marker.hover();
    await expect(label).toBeVisible();
    await page.mouse.move(1100, 850);
    await expect(label).toBeHidden();

    await page.keyboard.press('Tab');
    await expect(marker).toBeFocused();
    await expect(label).toBeVisible();
    await page.keyboard.press('Tab');
    await expect(page.locator('#outside')).toBeFocused();
    await expect(label).toBeHidden();

    await marker.evaluate(element => {
        const child = document.createElement('button');
        element.appendChild(child);
        child.focus();
    });
    await expect(marker.locator('button')).toBeFocused();
    await expect(label).toBeVisible();
    await page.locator('#outside').focus();
    await expect(label).toBeHidden();

    await marker.evaluate(element => element.classList.add('annotation-marker-selected'));
    await expect(label).toBeVisible();
    await marker.evaluate(element => element.classList.remove('annotation-marker-selected'));
    await expect(label).toBeHidden();

    await label.evaluate(element => element.classList.add('label-editing'));
    await expect(label).toBeVisible();
    await label.evaluate(element => element.classList.remove('label-editing'));
    await expect(label).toBeHidden();
});

test('read-only marker labels stay visible', async ({ page }) => {
    await mount(page, false);
    await expect(page.locator('.annotation-label')).toBeVisible();
});
