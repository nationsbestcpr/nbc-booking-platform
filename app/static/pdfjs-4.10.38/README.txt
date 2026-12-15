PDF.js 4.10.38 (pdfjs-dist on npm, Mozilla, Apache 2.0): build/pdf.min.mjs and build/pdf.worker.min.mjs,
renamed .js so every server sends them as JavaScript. Used only by the Preview on the instructor form
(app/static/vendor-apply.js) to draw PDF pages where the browser has no PDF viewer of its own (Android).
