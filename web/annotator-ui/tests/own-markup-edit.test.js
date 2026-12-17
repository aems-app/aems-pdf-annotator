import { readFileSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';
import { JSDOM } from 'jsdom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const source = (name) => {
  const path = join(dirname(fileURLToPath(import.meta.url)), '../src', name);
  return `${readFileSync(path, 'utf8')}\n//# sourceURL=${pathToFileURL(path).href}`;
};

describe('own markup editing with real pointer and click sequences', () => {
  let dom;
  let w;
  let d;
  let boxes;
  let selection;
  let wrapper;
  let adapter;
  let helpers;
  let tool;
  let controller;
  let annotations;
  let modal;
  const annotation = {
    stable_id: 'own-text', page_index: 0, type: 'textbox',
    etag: 'fixture-own-text',
    content: 'Check units', rect: [80, 100, 180, 128], color: 'amber',
  };

  beforeEach(() => {
    dom = new JSDOM(`<!doctype html><body>
      <div id="pdfPreviewModal"><button class="js-toggle-markup">Markup</button>
        <div id="pdfGradedCommentsList"></div>
        <div id="pdfGradedContainer"><div class="pdf-page-wrapper" data-page-num="1">
          <canvas width="600" height="800"></canvas><div class="pdf-annotation-overlay"></div>
        </div></div>
      </div>`, { url: 'http://localhost', runScripts: 'outside-only', pretendToBeVisual: true });
    w = dom.window;
    d = w.document;
    w.bootstrap = { Modal: { getInstance: () => null } };
    // jsdom lacks the browser's contentEditable reflection and pointer capture.
    Object.defineProperty(w.HTMLElement.prototype, 'contentEditable', {
      get() { return this.getAttribute('contenteditable') || 'inherit'; },
      set(value) { this.setAttribute('contenteditable', value); },
      configurable: true,
    });
    Object.defineProperty(w.HTMLElement.prototype, 'isContentEditable', {
      get() { return this.getAttribute('contenteditable') === 'true'; }, configurable: true,
    });
    w.HTMLElement.prototype.setPointerCapture = () => {};
    w.HTMLElement.prototype.releasePointerCapture = () => {};
    const width = (el) => parseFloat(el.style.width) || (el.classList.contains('markup-textbox-measure') ? 100 : 600);
    const height = (el) => parseFloat(el.style.height) || (el.classList.contains('markup-textbox-measure') ? 28 : 800);
    for (const prop of ['offsetWidth', 'clientWidth']) Object.defineProperty(w.HTMLElement.prototype, prop, { get() { return width(this); }, configurable: true });
    for (const prop of ['offsetHeight', 'clientHeight']) Object.defineProperty(w.HTMLElement.prototype, prop, { get() { return height(this); }, configurable: true });
    for (const [prop, style] of [['offsetLeft', 'left'], ['offsetTop', 'top']]) Object.defineProperty(w.HTMLElement.prototype, prop, { get() { return parseFloat(this.style[style]) || 0; }, configurable: true });
    w.HTMLElement.prototype.getBoundingClientRect = function () {
      const left = parseFloat(this.style.left) || 0;
      const top = parseFloat(this.style.top) || 0;
      return { left, top, width: width(this), height: height(this), right: left + width(this), bottom: top + height(this) };
    };
    w.PdfPreviewModalViewer = { resolvePdfjsLib: () => null };
    tool = 'select';
    // Raster drawing is unrelated; keep actual textbox, selection, modal and CRUD paths.
    w.PdfPreviewModalDrawingCanvas = {
      getActiveTool: () => tool, getActiveColor: () => ({ rgb: [0, 0, 0] }),
      setMarkupMode() {}, loadStrokesFromAnnotations() {}, ensureCanvasForPage() {}, redrawPage() {},
      hitTestStroke: () => null, isDrawingActive: () => false,
    };
    for (const name of ['utils', 'annotation-helpers', 'rendering', 'modal-state', 'annotation-controller', 'textbox', 'markup-selection']) {
      w.eval(source(`pdf-preview-modal/${name}.js`));
    }
    // Expose the existing history action without opening a PDF/network viewer.
    w.eval(source('pdf-preview-modal.js').replace('window.PdfPreviewModal.__test = {',
      'window.PdfPreviewModal.__test = { performUndo, performRedo,'));
    const factory = w.PdfPreviewModalAnnotationController.createAnnotationController;
    w.PdfPreviewModalAnnotationController.createAnnotationController = (options) => {
      annotations = options.getAnnotationsData;
      options.setAnnotationsData({ 0: [{ ...annotation }] });
      controller = factory(options);
      return controller;
    };
    adapter = {
      updateAnnotation: vi.fn(async (_assignment, _submission, _id, body) => ({ success: true, annotation: { ...annotation, ...body } })),
      createAnnotation: vi.fn(async () => ({ success: true })),
      deleteAnnotation: vi.fn(async () => ({ success: true })),
    };
    modal = w.PdfPreviewModal.createPdfPreviewModal({ assignmentId: 'a', submissionId: 's', modeAdapter: adapter });
    const viewport = {
      width: 600, height: 800, scale: 1,
      convertToPdfPoint: (x, y) => [x, y], convertToViewportPoint: (x, y) => [x, y],
      convertToViewportRectangle: (rect) => rect,
    };
    w.__pdfGradedViewer = { getViewportForPage: () => viewport };
    boxes = w.PdfPreviewModalTextbox;
    selection = w.PdfPreviewModalMarkupSelection;
    helpers = w.PdfPreviewModal.__test;
    wrapper = d.querySelector('.pdf-page-wrapper');
    helpers.refreshMarkupFromAnnotations();
    d.querySelector('.js-toggle-markup').click();
    expect(boxes.getPageTextboxes(0)).toHaveLength(1);
  });

  afterEach(() => { dom?.window.close(); });

  function pointer(target, type, x = 90, y = 110) {
    const event = new w.MouseEvent(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, button: 0 });
    Object.defineProperty(event, 'pointerId', { value: 1 });
    target.dispatchEvent(event);
  }

  function click(target, x = 90, y = 110, detail = 1) {
    pointer(target, 'pointerdown', x, y);
    pointer(target, 'pointerup', x, y);
    target.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, clientX: x, clientY: y, detail }));
  }

  const settle = () => new Promise((resolve) => w.setTimeout(resolve, 80));

  const commentRows = () => Array.from(d.querySelectorAll('#pdfGradedCommentsList .list-group-item'));

  it.each(['save', 'delete'])('a text box %s refusal is visible to the teacher', async action => {
    const entry = boxes.getPageTextboxes(0)[0];
    if (action === 'save') {
      adapter.updateAnnotation.mockRejectedValueOnce(new Error('Host refused text box save'));
      boxes.onTextboxCommitted(entry);
    } else {
      adapter.deleteAnnotation.mockRejectedValueOnce(new Error('Host refused text box delete'));
      boxes.onTextboxDeleted(entry);
    }
    await settle();
    expect(d.querySelector('.alert-danger')?.textContent).toContain(`Host refused text box ${action}`);
  });
  it.each(['save', 'delete'])('an unsuccessful text box %s response is visible', async action => {
    const entry = boxes.getPageTextboxes(0)[0];
    if (action === 'save') {
      adapter.updateAnnotation.mockResolvedValueOnce({ success: false, error: 'Save rejected' });
      boxes.onTextboxCommitted(entry);
    } else {
      adapter.deleteAnnotation.mockResolvedValueOnce({ success: false, error: 'Delete rejected' });
      boxes.onTextboxDeleted(entry);
    }
    await settle();
    expect(d.querySelector('.alert-danger')?.textContent).toContain(action === 'save' ? 'Save rejected' : 'Delete rejected');
    expect(annotations()[0]).toHaveLength(1);
  });

  it('140e: a queued comment-column refresh is harmless after the modal is destroyed', async () => {
    await settle();
    const frames = [];
    w.requestAnimationFrame = callback => { frames.push(callback); return 1; };
    helpers.refreshMarkupFromAnnotations();
    expect(frames).toHaveLength(1);
    modal.destroy();
    const errors = [];
    frames.forEach(callback => {
      try { callback(); } catch (error) { errors.push(error.message); }
    });
    expect(errors).toEqual([]);
  });

  it('140e: reloaded teacher text boxes appear with their author in the comment column', () => {
    const ann = annotations()[0][0];
    ann.source = 'HUMAN';
    ann.author_name = 'Teacher Example';
    controller.renderList();
    expect(commentRows()).toHaveLength(1);
    expect(commentRows()[0].textContent).toContain('Check units');
    expect(commentRows()[0].dataset.annotationSource).toBe('HUMAN');
    expect(commentRows()[0].querySelector('.source-human .bi-person-fill')).not.toBeNull();
    expect(commentRows()[0].querySelector('.grader-name-badge').title).toBe('Teacher Example');
  });

  it('140e: a newly committed text box appears immediately and disappears when creation is undone', async () => {
    adapter.createAnnotation.mockResolvedValue({ success: true, annotation: {
      ...annotation, stable_id: 'new-box', content: 'New teacher comment', source: 'HUMAN',
    } });
    const entry = boxes.createTextbox(0, wrapper, 160, 180);
    entry.contentElement.textContent = 'New teacher comment';
    entry.contentElement.dispatchEvent(new w.InputEvent('input', { bubbles: true }));
    entry.contentElement.dispatchEvent(new w.Event('blur')); 
    await settle();
    expect(commentRows().map(row => row.dataset.annotationStableId)).toContain('new-box');
    await helpers.performUndo();
    await settle();
    expect(adapter.deleteAnnotation).toHaveBeenCalled();
    expect(commentRows().map(row => row.dataset.annotationStableId)).not.toContain('new-box');
  });

  it('140e: text-box text edits and moves redraw the saved comment column', async () => {
    controller.renderList();
    const entry = boxes.getPageTextboxes(0)[0];
    boxes.editTextbox(entry);
    entry.contentElement.textContent = '<b>Teacher edit</b>';
    entry.contentElement.dispatchEvent(new w.InputEvent('input', { bubbles: true }));
    entry.contentElement.dispatchEvent(new w.Event('blur')); 
    await settle();
    expect(commentRows()).toHaveLength(1);
    expect(commentRows()[0].querySelector('.annotation-content').textContent).toBe('<b>Teacher edit</b>');
    expect(commentRows()[0].querySelector('b')).toBeNull();
    selection.select('textbox', boxes.getPageTextboxes(0)[0], 0, wrapper);
    const overlay = d.querySelector('.markup-selection-overlay');
    pointer(overlay, 'pointerdown');
    pointer(overlay, 'pointermove', 110, 130);
    pointer(overlay, 'pointerup', 110, 130);
    await settle();
    expect(commentRows()).toHaveLength(1);
    expect(annotations()[0][0].rect[0]).toBe(100);
  });

  it('140e: delete removes the teacher comment and undo restores it', async () => {
    controller.renderList();
    expect(commentRows()).toHaveLength(1);
    selection.select('textbox', boxes.getPageTextboxes(0)[0], 0, wrapper);
    selection.onDeleteRequested();
    await settle();
    expect(commentRows()).toHaveLength(0);
    adapter.createAnnotation.mockResolvedValue({ success: true, annotation });
    await helpers.performUndo();
    await settle();
    expect(commentRows()).toHaveLength(1);
  });

  it('140e: notes and text boxes share page/y order; empty ink and offscreen boxes stay out', () => {
    const data = annotations();
    data[0].push({ ...annotation, stable_id: 'earlier', content: 'Earlier', rect: [80, 20, 180, 48] });
    data[0].push({ ...annotation, stable_id: 'empty', type: 'drawing', content: '' });
    data[0].push({ ...annotation, stable_id: 'offscreen', rect: [80, 900, 180, 928] });
    helpers.refreshMarkupFromAnnotations();
    controller.renderList();
    expect(commentRows().map(row => row.dataset.annotationStableId)).toEqual(['earlier', 'own-text']);
    expect(commentRows().map(row => row.querySelector('.badge').textContent)).toEqual(['1.1', '1.2']);
  });

  it('a stationary second click edits the selected box without a move save or lost focus', async () => {
    const entry = boxes.getPageTextboxes(0)[0];
    click(entry.element);
    const overlay = d.querySelector('.markup-selection-overlay');
    expect(overlay).not.toBeNull();
    click(overlay);
    entry.contentElement.dispatchEvent(new w.MouseEvent('dblclick', { bubbles: true, detail: 2 }));
    expect.soft(adapter.updateAnnotation).not.toHaveBeenCalled();
    expect.soft(d.activeElement).toBe(entry.contentElement);
    const range = d.createRange();
    range.setStart(entry.contentElement.firstChild, 3);
    range.collapse(true);
    w.getSelection().removeAllRanges();
    w.getSelection().addRange(range);
    await settle();
    expect(adapter.updateAnnotation).not.toHaveBeenCalled();
    expect(boxes.getPageTextboxes(0)[0].element === entry.element, 'the active textbox must survive refresh').toBe(true);
    expect(d.activeElement).toBe(entry.contentElement);
    expect(w.getSelection().anchorOffset).toBe(3);
  });

  it.each([0, 1, 3])('pointer jitter of %i pixels neither moves nor saves the box', async (distance) => {
    const entry = boxes.getPageTextboxes(0)[0];
    selection.select('textbox', entry, 0, wrapper);
    const overlay = d.querySelector('.markup-selection-overlay');
    const initial = entry.element.style.left;
    pointer(overlay, 'pointerdown');
    for (let dx = 1; dx <= distance; dx++) pointer(overlay, 'pointermove', 90 + dx);
    pointer(overlay, 'pointerup', 90 + distance);
    await settle();
    expect(adapter.updateAnnotation).not.toHaveBeenCalled();
    expect(entry.element.style.left).toBe(initial);
  });

  it('a drag crossing the threshold with incremental movement saves its full displacement once', async () => {
    const entry = boxes.getPageTextboxes(0)[0];
    selection.select('textbox', entry, 0, wrapper);
    const overlay = d.querySelector('.markup-selection-overlay');
    pointer(overlay, 'pointerdown');
    for (let dx = 1; dx <= 8; dx++) pointer(overlay, 'pointermove', 90 + dx);
    pointer(overlay, 'pointerup', 98);
    await settle();
    expect(adapter.updateAnnotation).toHaveBeenCalledTimes(1);
    expect(adapter.updateAnnotation.mock.calls[0][3].rect[0]).toBe(88);
  });

  it('clicking the selected box after a saved drag edits its live replacement', async () => {
    const entry = boxes.getPageTextboxes(0)[0];
    selection.select('textbox', entry, 0, wrapper);
    let overlay = d.querySelector('.markup-selection-overlay');
    pointer(overlay, 'pointerdown');
    pointer(overlay, 'pointermove', 110);
    pointer(overlay, 'pointerup', 110);
    await settle();
    expect(adapter.updateAnnotation).toHaveBeenCalledTimes(1);
    const liveEntry = boxes.getPageTextboxes(0)[0];
    expect(liveEntry.element.isConnected).toBe(true);
    overlay = d.querySelector('.markup-selection-overlay');
    click(overlay, 110);
    await settle();
    expect(d.activeElement === liveEntry.contentElement, 'click after drag must focus the connected textbox').toBe(true);
    expect(liveEntry.element.classList.contains('editing')).toBe(true);
    expect(adapter.updateAnnotation).toHaveBeenCalledTimes(1);
  });

  it('an annotation refresh preserves the edited textbox, focus, draft and caret', () => {
    const entry = boxes.getPageTextboxes(0)[0];
    boxes.editTextbox(entry);
    entry.contentElement.textContent = 'Draft text';
    entry.contentElement.dispatchEvent(new w.InputEvent('input', { bubbles: true }));
    const range = d.createRange();
    range.setStart(entry.contentElement.firstChild, 2);
    range.setEnd(entry.contentElement.firstChild, 5);
    w.getSelection().removeAllRanges();
    w.getSelection().addRange(range);
    helpers.refreshMarkupFromAnnotations();
    expect(boxes.getPageTextboxes(0)[0].element === entry.element, 'refresh must preserve the editing DOM node').toBe(true);
    expect(d.activeElement).toBe(entry.contentElement);
    expect(entry.contentElement.textContent).toBe('Draft text');
    expect([w.getSelection().anchorOffset, w.getSelection().focusOffset]).toEqual([2, 5]);
    expect(d.querySelectorAll('.textbox-layer .markup-textbox')).toHaveLength(1);
  });

  it('Text tool click on an existing box edits it instead of creating an overlapping box', async () => {
    tool = 'text';
    const entry = boxes.getPageTextboxes(0)[0];
    click(entry.element);
    await settle();
    expect(boxes.getPageTextboxes(0).length, 'Text tool must not add another box over an existing one').toBe(1);
    expect(d.activeElement).toBe(entry.contentElement);
    expect(entry.element.classList.contains('editing')).toBe(true);
    expect(adapter.createAnnotation).not.toHaveBeenCalled();
  });

  it.each(['select', 'text'])('clicking inside a %s-tool editor preserves its caret and does not create markup', (activeTool) => {
    tool = activeTool;
    const entry = boxes.getPageTextboxes(0)[0];
    selection.select('textbox', entry, 0, wrapper);
    boxes.editTextbox(entry);
    const range = d.createRange();
    range.setStart(entry.contentElement.firstChild, 2);
    range.collapse(true);
    w.getSelection().removeAllRanges();
    w.getSelection().addRange(range);
    click(entry.contentElement);
    expect(boxes.getPageTextboxes(0).length, 'click inside editor must not create another box').toBe(1);
    expect(d.activeElement).toBe(entry.contentElement);
    expect(w.getSelection().anchorOffset).toBe(2);
  });

  it('Text tool still creates a focused box when clicking an empty page area', () => {
    tool = 'text';
    click(wrapper.querySelector('canvas'), 300, 350);
    expect(boxes.getPageTextboxes(0).length).toBe(2);
    const created = boxes.getPageTextboxes(0)[1];
    expect(d.activeElement).toBe(created.contentElement);
    expect(created.element.classList.contains('editing')).toBe(true);
    expect(created.annotationId).toBeNull();
  });

  it('refresh removes obsolete nonediting boxes while retaining the active editor', () => {
    boxes.loadTextboxesFromAnnotations([
      { ...annotation, pageIdx: 0, annotationId: 'own-text', x: 80, y: 100 },
      { ...annotation, pageIdx: 0, annotationId: 'obsolete', x: 200, y: 200 },
    ], [wrapper]);
    const [editing, obsolete] = boxes.getPageTextboxes(0);
    boxes.editTextbox(editing);
    helpers.refreshMarkupFromAnnotations();
    expect(boxes.getPageTextboxes(0).length).toBe(1);
    expect(boxes.getPageTextboxes(0)[0].element === editing.element, 'refresh preserves active editor while repainting other boxes').toBe(true);
    expect(obsolete.element.isConnected).toBe(false);
    expect(d.activeElement).toBe(editing.contentElement);
  });

  it('destroy still removes editing boxes and their page entries', () => {
    const entry = boxes.getPageTextboxes(0)[0];
    boxes.editTextbox(entry);
    boxes.destroy();
    expect(boxes.getPageTextboxes(0).length).toBe(0);
    expect(entry.element.isConnected).toBe(false);
    expect(d.activeElement === entry.contentElement).toBe(false);
  });

  it.each([
    ['stable ID', { stable_id: 'stable-only' }, 'stable-only'],
    ['legacy ID', { id: 'legacy-only' }, 'legacy-only'],
    ['unsaved box', {}, null],
  ])('loads a %s without duplicating an active editor', (_name, identity, expectedId) => {
    const editor = boxes.getPageTextboxes(0)[0];
    boxes.editTextbox(editor);
    boxes.loadTextboxesFromAnnotations([
      { type: 'textbox', pageIdx: 0, x: 250, y: 300, content: 'Another note', ...identity },
      { type: 'textbox', pageIdx: 0, annotationId: 'own-text', x: 80, y: 100 },
    ], [wrapper]);
    expect(boxes.getPageTextboxes(0).length).toBe(2);
    expect(boxes.getPageTextboxes(0)[0].element === editor.element).toBe(true);
    expect(boxes.getPageTextboxes(0)[1].annotationId).toBe(expectedId);
    expect(d.activeElement).toBe(editor.contentElement);
  });

  it('resolves a stale textbox by its ID after unrelated entries on the same page', () => {
    const stale = boxes.getPageTextboxes(0)[0];
    boxes.loadTextboxesFromAnnotations([
      { type: 'textbox', pageIdx: 0, annotationId: 'other', x: 250, y: 300, content: 'Another note' },
      { type: 'textbox', pageIdx: 0, annotationId: 'own-text', x: 120, y: 140, content: 'Moved note' },
    ], [wrapper]);
    const live = boxes.getPageTextboxes(0)[1];
    expect(stale.element.isConnected).toBe(false);
    expect(boxes.getTextboxCanvasRect(stale, wrapper)).toEqual([120, 140, 220, 168]);
    boxes.editTextbox(stale);
    expect(d.activeElement).toBe(live.contentElement);
    expect(live.element.classList.contains('editing')).toBe(true);
    expect(boxes.getPageTextboxes(0)[0].element.classList.contains('editing')).toBe(false);
  });

  it('a comment editor raises its parent marker above later markers and restores it on collapse', () => {
    const overlay = d.querySelector('.pdf-annotation-overlay');
    overlay.innerHTML = '<div class="annotation-marker" style="z-index:10"><div class="annotation-label"></div></div><div class="annotation-marker" style="z-index:10"></div>';
    const label = overlay.querySelector('.annotation-label');
    const marker = label.parentElement;
    const laterMarker = marker.nextElementSibling;
    helpers.setupLabelTooltipEvents(label, 'Existing feedback');
    label.dispatchEvent(new w.MouseEvent('click', { bubbles: true, detail: 1 }));
    label.dispatchEvent(new w.MouseEvent('click', { bubbles: true, detail: 2 }));
    label.dispatchEvent(new w.MouseEvent('dblclick', { bubbles: true, detail: 2 }));
    const editor = label.querySelector('textarea.inline-annotation-editor');
    expect(d.activeElement).toBe(editor);
    expect(Number(marker.style.zIndex)).toBeGreaterThan(Number(laterMarker.style.zIndex));
    click(editor);
    expect(d.activeElement).toBe(editor);
    helpers.collapseInlineLabel(label);
    expect(marker.style.zIndex).toBe('10');
  });

  it('293d: a markup drag ending over the same textbox keeps selection after the click', async () => {
    const entry = boxes.getPageTextboxes(0)[0];
    click(entry.element);
    const overlay = d.querySelector('.markup-selection-overlay');
    pointer(overlay, 'pointerdown');
    pointer(overlay, 'pointermove', 100, 115);
    pointer(overlay, 'pointerup', 100, 115);
    expect(selection.hasSelection()).toBe(true);
    overlay.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, clientX: 100, clientY: 115 }));
    expect(selection.hasSelection(), 'the synthesized click must not open the editor').toBe(true);
    await settle();
    const liveEntry = boxes.getPageTextboxes(0)[0];
    expect(selection.getSelected()?.entry === liveEntry).toBe(true);
    expect(liveEntry.element.classList.contains('selected')).toBe(true);
    expect(liveEntry.element.classList.contains('editing')).toBe(false);
    click(d.querySelector('.markup-selection-delete'));
    await settle();
    expect(adapter.deleteAnnotation).toHaveBeenCalledTimes(1);
    expect(boxes.getPageTextboxes(0)).toHaveLength(0);
  });

  it('293d: a textbox refresh leaves a stroke selection intact', () => {
    const stroke = { annotationId: 'stroke-fixture', points: [{ x: 20, y: 20 }, { x: 40, y: 40 }] };
    w.PdfPreviewModalDrawingCanvas.getStrokeBounds = () => ({ minX: 20, minY: 20, maxX: 40, maxY: 40 });
    selection.select('stroke', stroke, 0, wrapper);
    helpers.refreshMarkupFromAnnotations();
    expect(selection.getSelected()?.entry === stroke).toBe(true);
    expect(d.querySelector('.markup-selection-delete')?.isConnected).toBe(true);
  });

  it('293d: refreshing a removed selected textbox clears its overlay', () => {
    selection.select('textbox', boxes.getPageTextboxes(0)[0], 0, wrapper);
    annotations()[0].splice(0);
    helpers.refreshMarkupFromAnnotations();
    expect(selection.hasSelection()).toBe(false);
    expect(d.querySelector('.markup-selection-overlay')).toBeNull();
  });

  it('FIX6: textbox refresh during a captured review drag saves the final rect', async () => {
    d.querySelector('.js-toggle-markup').click();
    const entry = boxes.getPageTextboxes(0)[0];
    pointer(entry.element, 'pointerdown');
    const overlay = d.querySelector('.markup-selection-overlay');
    pointer(overlay, 'pointermove', 110, 130);
    helpers.refreshMarkupFromAnnotations();
    expect.soft(overlay.isConnected).toBe(true);
    expect.soft(boxes.getPageTextboxes(0)[0] === entry).toBe(true);
    pointer(overlay, 'pointermove', 130, 150);
    pointer(overlay, 'pointerup', 130, 150);
    await settle();
    expect(adapter.updateAnnotation).toHaveBeenCalledTimes(1);
    expect(adapter.updateAnnotation.mock.calls[0][3].rect.slice(0, 2)).toEqual([120, 140]);
    expect(selection.getSelected()?.entry === boxes.getPageTextboxes(0)[0]).toBe(true);
  });

  it('FIX6: persistence timeout rebinds selection to the live textbox', () => {
    selection.select('textbox', boxes.getPageTextboxes(0)[0], 0, wrapper);
    helpers.setPendingDrawingSaves(1);
    // Drive the real bounded retry path synchronously; no source-only shortcut.
    const retries = [];
    w.setTimeout = callback => { retries.push(callback); return retries.length; };
    helpers.refreshMarkupFromAnnotations();
    for (let count = 0; retries.length && count < 200; count++) retries.shift()();
    expect(helpers.getMarkupRefreshState().retryArmed).toBe(false);
    const live = boxes.getPageTextboxes(0)[0];
    expect.soft(selection.getSelected()?.entry === live).toBe(true);
    expect.soft(live.element.classList.contains('selected')).toBe(true);
    expect(d.querySelector('.markup-selection-delete')?.isConnected).toBe(true);
  });

  // Instructor feedback, 2026-11-08 (item a): a teacher text box is dragged in normal review mode like the
  // other comments, without reopening the markup tool first.
  describe('241a: dragging a teacher text box in normal review mode', () => {
    beforeEach(() => {
      d.querySelector('.js-toggle-markup').click();
      selection.init(); // The real modal initializes keyboard handling on show.
    });

    function drag(target, toX, toY, fromX = 90, fromY = 110) {
      pointer(target, 'pointerdown', fromX, fromY);
      const overlay = d.querySelector('.markup-selection-overlay') || target;
      for (let step = 1; step <= 4; step++) {
        pointer(overlay, 'pointermove', fromX + ((toX - fromX) * step) / 4, fromY + ((toY - fromY) * step) / 4);
      }
      pointer(overlay, 'pointerup', toX, toY);
      overlay.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true, clientX: toX, clientY: toY }));
    }

    it('moves the box and saves its new position once', async () => {
      const entry = boxes.getPageTextboxes(0)[0];
      drag(entry.element, 110, 130);
      await settle();
      expect(adapter.updateAnnotation).toHaveBeenCalledTimes(1);
      expect(adapter.updateAnnotation.mock.calls[0][3].rect.slice(0, 2)).toEqual([100, 120]);
      expect(annotations()[0][0].rect[0]).toBe(100);
      const liveEntry = boxes.getPageTextboxes(0)[0];
      expect(liveEntry.element.classList.contains('editing')).toBe(false);
      expect(selection.getSelected()?.entry === liveEntry).toBe(true);
      expect(liveEntry.element.classList.contains('selected')).toBe(true);
      expect(d.querySelector('.markup-selection-delete')?.isConnected).toBe(true);
    });

    it('a stationary click keeps selection without saving or opening the editor', async () => {
      const entry = boxes.getPageTextboxes(0)[0];
      // The browser routes the captured pointer's release to the selection overlay.
      drag(entry.element, 90, 110);
      await settle();
      expect(adapter.updateAnnotation).not.toHaveBeenCalled();
      expect(entry.element.classList.contains('editing')).toBe(false);
      expect(selection.getSelected()?.entry === entry).toBe(true);
      expect(entry.element.classList.contains('selected')).toBe(true);
      expect(d.querySelector('.markup-selection-delete')?.isConnected).toBe(true);
    });

    it.each([false, true])('293d: release retains the box and X, which deletes (drag=%s)', async moved => {
      const entry = boxes.getPageTextboxes(0)[0];
      pointer(entry.element, 'pointerdown');
      const overlay = d.querySelector('.markup-selection-overlay');
      expect(selection.getSelected()?.entry === entry).toBe(true);
      if (moved) pointer(overlay, 'pointermove', 110, 130);
      pointer(overlay, 'pointerup', moved ? 110 : 90, moved ? 130 : 110);
      expect(selection.hasSelection(), 'pointerup must retain selection').toBe(true);
      expect(overlay.isConnected).toBe(true);
      overlay.dispatchEvent(new w.MouseEvent('click', { bubbles: true, cancelable: true,
        clientX: moved ? 110 : 90, clientY: moved ? 130 : 110 }));
      await settle();
      const liveEntry = boxes.getPageTextboxes(0)[0];
      expect(selection.getSelected()?.entry === liveEntry).toBe(true);
      expect(liveEntry.element.classList.contains('selected')).toBe(true);
      click(d.querySelector('.markup-selection-overlay'));
      expect(selection.hasSelection(), 'another click on the review selection keeps the X').toBe(true);
      const deleteButton = d.querySelector('.markup-selection-delete');
      expect(deleteButton?.isConnected).toBe(true);
      click(deleteButton);
      await settle();
      expect(adapter.deleteAnnotation).toHaveBeenCalledTimes(1);
      expect(adapter.deleteAnnotation.mock.calls[0][2]).toBe('own-text');
      expect(boxes.getPageTextboxes(0)).toHaveLength(0);
      expect(annotations()[0] || []).toHaveLength(0);
      expect(selection.hasSelection()).toBe(false);
      expect(d.querySelector('.markup-selection-overlay')).toBeNull();
    });

    it.each(['outside', 'sidebar', 'Escape'])('293d: selection clears on %s', async action => {
      drag(boxes.getPageTextboxes(0)[0].element, 90, 110);
      expect(selection.hasSelection()).toBe(true);
      if (action === 'outside') click(wrapper, 400, 500);
      else if (action === 'sidebar') click(d.querySelector('#pdfGradedCommentsList'));
      else d.dispatchEvent(new w.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      expect(selection.hasSelection()).toBe(false);
      expect(d.querySelector('.markup-selection-overlay')).toBeNull();
      expect(adapter.deleteAnnotation).not.toHaveBeenCalled();
    });

    it('a cancelled drag puts the box back, clears the selection and saves nothing', async () => {
      const entry = boxes.getPageTextboxes(0)[0];
      const start = [entry.element.style.left, entry.element.style.top];
      pointer(entry.element, 'pointerdown');
      const overlay = d.querySelector('.markup-selection-overlay');
      pointer(overlay, 'pointermove', 110, 130);
      pointer(overlay, 'pointermove', 130, 150);
      expect(entry.element.style.left).not.toBe(start[0]);
      pointer(overlay, 'pointercancel', 130, 150);
      await settle();
      expect([entry.element.style.left, entry.element.style.top]).toEqual(start);
      expect(d.querySelector('.markup-selection-overlay')).toBeNull();
      expect(entry.element.classList.contains('selected')).toBe(false);
      expect(adapter.updateAnnotation).not.toHaveBeenCalled();
    });

    it('a box being edited is not dragged', async () => {
      const entry = boxes.getPageTextboxes(0)[0];
      boxes.editTextbox(entry);
      drag(entry.contentElement, 110, 130);
      await settle();
      expect(adapter.updateAnnotation).not.toHaveBeenCalled();
      expect(d.activeElement).toBe(entry.contentElement);
    });

    it('undo puts a dragged box back where it was and redo moves it again', async () => {
      const entry = boxes.getPageTextboxes(0)[0];
      drag(entry.element, 110, 130);
      await settle();
      expect(annotations()[0][0].rect[0]).toBe(100);
      await helpers.performUndo();
      await settle();
      expect(adapter.updateAnnotation).toHaveBeenCalledTimes(2);
      expect(adapter.updateAnnotation.mock.calls[1][3]).toMatchObject({ page_index: 0, rect: [80, 100, 180, 128] });
      expect(annotations()[0][0].rect[0]).toBe(80);
      expect(boxes.getPageTextboxes(0)[0].element.style.left).toBe('80px');
      expect(adapter.deleteAnnotation).not.toHaveBeenCalled();
      await helpers.performRedo();
      await settle();
      expect(adapter.updateAnnotation).toHaveBeenCalledTimes(3);
      expect(adapter.updateAnnotation.mock.calls[2][3]).toEqual(adapter.updateAnnotation.mock.calls[0][3]);
      expect(annotations()[0][0].rect[0]).toBe(100);
    });
  });

  // 241 review: PyMuPDF ignores a Rect on Ink, so a rect-only undo of a moved stroke reported
  // success and left it moved. Undo restores the stroke's points; redo replays the moved ones.
  it('undo of a moved ink stroke sends its original points, redo the moved ones', async () => {
    const stroke = {
      stable_id: 'ink-1', page_index: 0, type: 'drawing', content: '', drawing_style: 'pen',
      points: [[10, 20], [40, 60]], rect: [10, 20, 40, 60],
    };
    annotations()[0].push(stroke);
    adapter.updateAnnotation.mockImplementation(async (_a, _s, _id, body) => ({
      success: true, annotation: { ...stroke, ...(body.points ? { points: body.points } : {}) },
    }));
    selection.onMoveCompleted({
      type: 'stroke', pageIdx: 0, sourcePageIdx: 0, targetPageIdx: 0,
      entry: { annotationId: 'ink-1', points: [{ x: 50, y: 80 }, { x: 80, y: 120 }] },
    });
    await settle();
    expect(adapter.updateAnnotation.mock.calls[0][3].points).toEqual([[50, 80], [80, 120]]);
    await helpers.performUndo();
    await settle();
    expect(adapter.updateAnnotation).toHaveBeenCalledTimes(2);
    expect(adapter.updateAnnotation.mock.calls[1][3]).toEqual({ page_index: 0, points: [[10, 20], [40, 60]] });
    await helpers.performRedo();
    await settle();
    expect(adapter.updateAnnotation.mock.calls[2][3].points).toEqual([[50, 80], [80, 120]]);
  });
});
