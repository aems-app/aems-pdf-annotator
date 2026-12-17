import { beforeEach, describe, expect, it, vi } from 'vitest';

const MODULE_PATH = '../src/pdf-preview-modal/sidebar-panel.js';

const loadSidebarPanelModule = async () => {
  await import(new URL(MODULE_PATH, import.meta.url));
  return window.PdfPreviewModalSidebarPanel;
};

describe('pdf preview sidebar panel name formatting', () => {
  beforeEach(() => {
    vi.resetModules();
    delete window.PdfPreviewModalSidebarPanel;
  });

  it('formats full mode as given name(s) plus surname initial', async () => {
    const sidebarPanel = await loadSidebarPanelModule();
    expect(
      sidebarPanel.formatDisplayName('Sample Reviewer (Instructor)', sidebarPanel.NAME_DISPLAY_MODE.FULL),
    ).toBe('Sample R.');
    expect(
      sidebarPanel.formatDisplayName('Test-Name Example', sidebarPanel.NAME_DISPLAY_MODE.FULL),
    ).toBe('Test-Name E.');
    expect(
      sidebarPanel.formatDisplayName('Sample Middle Example', sidebarPanel.NAME_DISPLAY_MODE.FULL),
    ).toBe('Sample Middle E.');
  });

  it('formats reduced mode as initials only', async () => {
    const sidebarPanel = await loadSidebarPanelModule();
    expect(
      sidebarPanel.formatDisplayName('Sample Reviewer', sidebarPanel.NAME_DISPLAY_MODE.REDUCED),
    ).toBe('S.R.');
    expect(
      sidebarPanel.formatDisplayName('Test-Name Example', sidebarPanel.NAME_DISPLAY_MODE.REDUCED),
    ).toBe('T-N.E.');
    expect(
      sidebarPanel.formatDisplayName('Sample Middle Example', sidebarPanel.NAME_DISPLAY_MODE.REDUCED),
    ).toBe('S.M.E.');
  });

  it('keeps single-token names as-is', async () => {
    const sidebarPanel = await loadSidebarPanelModule();
    expect(sidebarPanel.formatDisplayName('Sample', sidebarPanel.NAME_DISPLAY_MODE.REDUCED)).toBe('Sample');
  });

  it('keeps abbreviateName backward compatible with full mode', async () => {
    const sidebarPanel = await loadSidebarPanelModule();
    expect(sidebarPanel.abbreviateName('Sample Reviewer')).toBe('Sample R.');
  });
});
