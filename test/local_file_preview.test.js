'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync, spawnSync } = require('node:child_process');

const SCRIPT = path.join(__dirname, '..', 'scripts', 'local_file_preview.py');

function workbookBytes(root, workbookXml) {
  const archivePath = path.join(root, 'fixture.xlsx');
  const python = String.raw`import sys,zipfile
target=sys.argv[1]
files={
 'xl/workbook.xml':sys.stdin.buffer.read().decode('utf-8'),
 'xl/_rels/workbook.xml.rels':'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="worksheet"/><Relationship Id="rId2" Target="worksheets/sheet2.xml" Type="worksheet"/></Relationships>',
 'xl/worksheets/sheet1.xml':'<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>Case</t></is></c><c r="B1" t="inlineStr"><is><t>Source</t></is></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>&lt;img src=x&gt;</t></is></c><c r="B2"><f>1+1</f><v>2</v></c><c r="C2"><f>3+4</f></c></row></sheetData></worksheet>',
 'xl/worksheets/sheet2.xml':'<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>second sheet</t></is></c></row></sheetData></worksheet>'}
with zipfile.ZipFile(target,'w',zipfile.ZIP_DEFLATED) as z:
 for name,value in files.items(): z.writestr(name,value)
`;
  execFileSync('python3', ['-c', python.replace(/\\n/g, '\n'), archivePath], { input: workbookXml });
  return fs.readFileSync(archivePath);
}

function preview(bytes) {
  const result = spawnSync('python3', [SCRIPT], { input: bytes, encoding: 'utf8', timeout: 5000 });
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout);
}

test('XLSX preview shows values and cached formulas as inert data with Bid intake selected', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-xlsx-preview-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const xml = '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Bid intake" sheetId="1" r:id="rId1"/><sheet name="Other" sheetId="2" r:id="rId2"/></sheets></workbook>';
  const result = preview(workbookBytes(root, Buffer.from(xml)));
  assert.equal(result.ok, true);
  assert.equal(result.startSheet, 'Bid intake');
  assert.deepEqual(result.sheets.map(sheet => sheet.name), ['Bid intake', 'Other']);
  assert.deepEqual(result.sheets[0].rows[1].cells.map(cell => cell.value), ['<img src=x>', '2', '=3+4']);
});

test('XLSX preview refuses DTD input and malformed worksheet row numbers', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'pentacle-xlsx-malformed-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const dtd = '<!DOCTYPE workbook [<!ENTITY x "boom">]><workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Bid intake" sheetId="1" r:id="rId1"/><sheet name="Other" sheetId="2" r:id="rId2"/></sheets></workbook>';
  assert.deepEqual(preview(workbookBytes(root, Buffer.from(dtd))), { ok: false, reason: 'malformed' });

  const good = '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Bid intake" sheetId="1" r:id="rId1"/><sheet name="Other" sheetId="2" r:id="rId2"/></sheets></workbook>';
  // Rebuild the archive with an invalid row number to ensure malformed values
  // produce a bounded preview result rather than a Python traceback.
  const archivePath = path.join(root, 'malformed.xlsx');
  const singleSheet = '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Bid intake" sheetId="1" r:id="rId1"/></sheets></workbook>';
  const python = String.raw`import sys,zipfile
with zipfile.ZipFile(sys.argv[1],'w',zipfile.ZIP_DEFLATED) as z:
 z.writestr('xl/workbook.xml',sys.stdin.buffer.read())
 z.writestr('xl/_rels/workbook.xml.rels','<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="worksheet"/></Relationships>')
 z.writestr('xl/worksheets/sheet1.xml','<worksheet><sheetData><row r="invalid"><c r="A1"><v>1</v></c></row></sheetData></worksheet>')
`;
  execFileSync('python3', ['-c', python.replace(/\\n/g, '\n'), archivePath], { input: Buffer.from(singleSheet) });
  assert.deepEqual(preview(fs.readFileSync(archivePath)), { ok: false, reason: 'malformed' });
});
