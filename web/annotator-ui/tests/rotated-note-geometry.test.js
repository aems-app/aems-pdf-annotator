/** Defect class: on a turned page the marker stood beside the drawn icon, and moving it wrote another box. */
import { beforeAll, describe, expect, it } from 'vitest';

let rendering;
let modal;

beforeAll(async () => {
    await import('../src/pdf-preview-modal/rendering.js');
    await import('../src/pdf-preview-modal.js');
    rendering = window.PdfPreviewModalRendering;
    modal = window.PdfPreviewModal.__test;
});

function viewport(rotation) {
    const toViewport = {
        90: ([x, y]) => [y, x],
        180: ([x, y]) => [612 - x, y],
        270: ([x, y]) => [792 - y, 612 - x],
    }[rotation];
    return {
        rotation,
        viewBox: [0, 0, 612, 792],
        convertToViewportRectangle: (rect) => [
            ...toViewport(rect.slice(0, 2)),
            ...toViewport(rect.slice(2)),
        ],
    };
}

describe('rotated text note geometry', () => {
    it.each([
        [90, [200, 284, 216, 300], [492, 200, 508, 216], [216, 508]],
        [180, [184, 284, 200, 300], [412, 492, 428, 508], [184, 508]],
        [270, [184, 300, 200, 316], [300, 412, 316, 428], [184, 476]],
    ])('projects the drawn box at %i degrees and writes the original anchor', (rotation, drawn, expected, bottomRight) => {
        const annotation = { type: 'Text', rect: [200, 300, 216, 316], display_rect: drawn };
        const target = viewport(rotation);
        expect(rendering.convertTopLeftRectToViewport(annotation.display_rect, target)).toEqual(expected);
        expect(modal.annotationMovePdfRect(annotation, target, [200, 492], bottomRight))
            .toEqual([200, 476, 216, 492]);
    });

    it('keeps the box as drawn for other annotation types', () => {
        const annotation = { type: 'Highlight', rect: [2, 4, 6, 8] };
        expect(modal.annotationMovePdfRect(annotation, viewport(90), [6, 8], [2, 4])).toEqual([2, 4, 6, 8]);
    });
});
