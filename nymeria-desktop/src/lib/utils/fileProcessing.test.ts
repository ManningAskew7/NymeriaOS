import { describe, expect, it } from 'vitest';

import { getFileType, getSupportedFileExtensions, getTypeErrorMessage, inferMimeType } from './fileProcessing';

const DOCX = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
const XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';

describe('Office documents as chat attachments (#674)', () => {
  it('accepts .xlsx and .docx by their MIME type', () => {
    expect(getFileType(XLSX, 'budget.xlsx')).toBe('document');
    expect(getFileType(DOCX, 'letter.docx')).toBe('document');
  });

  it('falls back to the extension when the browser reports no usable type', () => {
    expect(inferMimeType('', 'Budget.XLSX')).toBe(XLSX);
    expect(getFileType('', 'budget.xlsx')).toBe('document');
    expect(getFileType('application/octet-stream', 'letter.docx')).toBe('document');
  });

  it('still refuses formats nothing can extract', () => {
    expect(getFileType('application/vnd.ms-excel', 'old.xls')).toBeNull();
    expect(getFileType('application/msword', 'old.doc')).toBeNull();
    expect(getFileType('', 'deck.pptx')).toBeNull();
    expect(getFileType('application/zip', 'bundle.zip')).toBeNull();
  });

  it('offers both in the file picker and names both in the refusal', () => {
    const accept = getSupportedFileExtensions().split(',');
    expect(accept).toEqual(expect.arrayContaining([XLSX, DOCX, '.xlsx', '.docx']));
    expect(getTypeErrorMessage()).toContain('DOCX, XLSX');
  });
});
