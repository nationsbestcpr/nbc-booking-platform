/* The instructor application: one step at a time, checks as you go, answers kept on this device,
   uploads with a progress bar. The path chosen on step 2 decides which steps follow (a step with data-paths
   shows only for those paths). Without this script every step shows at once and the form posts as usual. */
(function () {
  "use strict";
  var SCRIPT_SRC = (document.currentScript || {}).src || "";
  var form = document.getElementById("vendor-form");
  if (!form) return;
  var steps = Array.prototype.slice.call(form.querySelectorAll(".vstep"));
  var total = steps.length;
  var stepper = document.querySelector(".stepper");
  var stepLinks = stepper ? Array.prototype.slice.call(stepper.querySelectorAll("li")) : [];
  var bar = document.querySelector(".vapply > .progress .progress-bar");
  var counter = document.querySelector(".step-count");
  var nav = form.querySelector(".vnav");
  var back = form.querySelector("[data-back]");
  var next = form.querySelector("[data-next]");
  var submit = form.querySelector("[data-submit]");
  var savedNote = form.querySelector(".saved");
  var DRAFT_KEY = "nbc-vendor-application";
  var MAX_BYTES = 10 * 1024 * 1024;
  var current = 1, furthest = 1, videoGate = null;

  [stepper, document.querySelector(".vapply > .progress"), counter, next, back].forEach(function (el) {
    if (el) el.hidden = false;
  });
  var names = stepLinks.map(function (li) { return li.querySelector(".step-name").textContent; });

  /* ---------- Embedded in an iframe: tell the page how tall we are ---------- */
  var embedded = window.parent !== window;
  function postHeight() {
    if (!embedded) return;
    try { window.parent.postMessage({ type: "nbc-vendor-form-height", height: Math.ceil(document.body.getBoundingClientRect().height) }, "*"); }
    catch (e) {}
  }
  if (embedded) {
    if (window.ResizeObserver) new ResizeObserver(postHeight).observe(document.body);
    window.addEventListener("load", postHeight);
  }
  if (embedded && !form.elements.embed) {           // framed without ?embed=1: still the framed way after sending
    var flag = document.createElement("input"); flag.type = "hidden"; flag.name = "embed"; flag.value = "1";
    form.appendChild(flag);
  }
  var source = document.getElementById("f-source_page");
  if (source && !source.value) {
    try { source.value = embedded ? document.referrer : window.location.href; } catch (e) {}
  }

  /* ---------- Show-if rules: name=value, name!=value, name~value (a box ticked), name!~value ---------- */
  var rules = Array.prototype.slice.call(form.querySelectorAll("[data-show-if]"));
  function valuesOf(name) {
    var els = form.elements[name];
    if (!els) return [];
    if (els.length === undefined || els.tagName === "SELECT") els = [els];
    var out = [];
    Array.prototype.forEach.call(els, function (el) {
      if ((el.type === "radio" || el.type === "checkbox")) { if (el.checked && !el.disabled) out.push(el.value); }
      else if (el.value) out.push(el.value);
    });
    return out;
  }
  function ruleMatches(rule) {
    var m = rule.match(/^(\w+)(!?[=~])(.*)$/);
    if (!m) return true;
    var vals = valuesOf(m[1]), op = m[2], want = m[3];
    if (op === "=") return vals.indexOf(want) >= 0;
    if (op === "!=") return vals.length > 0 && vals.indexOf(want) < 0;
    if (op === "~") return vals.indexOf(want) >= 0;
    return vals.indexOf(want) < 0;                         // !~
  }
  /* ---------- The path decides the steps ---------- */
  function currentPath() { return valuesOf("path")[0] || ""; }
  function inPath(step) {
    var paths = step.getAttribute("data-paths"), path = currentPath();
    return !paths || !path || paths.split(" ").indexOf(path) >= 0;
  }
  function activeSteps() {
    return steps.filter(inPath).map(function (st) { return parseInt(st.getAttribute("data-step"), 10); });
  }
  function applyPath() {
    var active = activeSteps();
    steps.forEach(function (st, i) {
      var on = active.indexOf(i + 1) >= 0;
      st.classList.toggle("skipped", !on);
      if (stepLinks[i]) stepLinks[i].hidden = !on;
      var tag = st.querySelector(".step-tag");
      if (tag && on) tag.textContent = "Step " + (active.indexOf(i + 1) + 1);
      if (stepLinks[i] && on) stepLinks[i].querySelector(".dot").textContent = active.indexOf(i + 1) + 1;
    });
    return active;
  }

  function applyRules() {
    applyPath();
    rules.forEach(function (el) {
      var show = ruleMatches(el.getAttribute("data-show-if"));
      var needs = el.getAttribute("data-needs");
      if (needs && valuesOf(needs).length === 0) show = false;
      el.hidden = !show;
    });
    // Answers inside something hidden aren't sent (and aren't required).
    Array.prototype.forEach.call(form.querySelectorAll("input, select, textarea"), function (el) {
      if (el.type === "hidden" || el.name === "website") return;
      var hiddenBy = el.closest("[data-show-if][hidden]") || el.closest(".vstep.skipped");
      el.disabled = !!hiddenBy;
    });
    postHeight();
  }

  /* ---------- Errors ---------- */
  function errorBox(name) { return document.getElementById("err-" + name); }
  function setError(name, message) {
    var box = errorBox(name);
    if (box) { box.textContent = message || ""; box.hidden = !message; }
    var field = form.querySelector("#f-" + CSS.escape(name));
    if (field) { if (message) field.setAttribute("aria-invalid", "true"); else field.removeAttribute("aria-invalid"); }
  }
  function clearErrors(step) {
    Array.prototype.forEach.call(step.querySelectorAll(".error"), function (b) { b.hidden = true; b.textContent = ""; });
    Array.prototype.forEach.call(step.querySelectorAll("[aria-invalid]"), function (f) { f.removeAttribute("aria-invalid"); });
  }
  function stepOf(name) {
    var box = errorBox(name) || form.querySelector("[name='" + name + "']");
    var s = box && box.closest(".vstep");
    return s ? parseInt(s.getAttribute("data-step"), 10) : null;
  }

  /* ---------- Checking one step ---------- */
  function visible(el) { return !el.disabled && !el.closest("[hidden]"); }
  function checkStep(n) {
    var step = steps[n - 1], problems = [];
    clearErrors(step);
    function fail(name, message) { problems.push(name); setError(name, message); }

    if (n === 1 && videoGate && !videoGate.done) fail("video", "");
    Array.prototype.forEach.call(step.querySelectorAll("input[required], select[required], textarea[required]"), function (el) {
      if (!visible(el) || el.type === "checkbox" && el.name === "attest" || el.closest(".cert-row-edit")) return;
      if (el.type === "checkbox") {
        if (!el.checked) fail(el.name, {
          handbook_read: "Open and read the Instructor Handbook, then tick this box.",
          documents_consent: "Tick the box to say you understand how your documents are handled.",
          responsibilities_agree: "Read the Professional Responsibilities Agreement and tick the box to agree.",
          associate_terms_agree: "Read the Associate Partner terms and tick the box to agree."
        }[el.name] || "Tick this box.");
        return;
      }
      var v = el.type === "password" ? (el.value || "") : (el.value || "").trim();
      if (!v) return fail(el.name, el.name === "password_confirm" ? "Type the password again." :
                                   el.name === "password" ? "Choose a password for your account." : messageFor(el));
      if (el.name === "password" && v.length < (parseInt(el.getAttribute("minlength"), 10) || 10))
        return fail(el.name, "Use at least " + (el.getAttribute("minlength") || 10) + " characters.");
      if (el.name === "password_confirm" && form.elements.password && v !== form.elements.password.value)
        return fail(el.name, "The two passwords don't match.");
      if (el.type === "email" && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(v)) return fail(el.name, "Enter an email address like name@example.com.");
      if (el.type === "tel" && v.replace(/\D/g, "").length < 10) return fail(el.name, "Enter a phone number with area code.");
      if (el.name === "postal_code" && !/^\d{5}(-\d{4})?$/.test(v)) return fail(el.name, "Enter a 5-digit ZIP code.");
      if (el.type === "number" && (!/^\d+$/.test(v) || +v > 99)) return fail(el.name, "Enter a number from 0 to 99.");
      if (el.tagName === "TEXTAREA" && v.length < 20) return fail(el.name, "Tell us a little more (a few sentences).");
    });
    Array.prototype.forEach.call(step.querySelectorAll("[data-required-group]"), function (group) {
      if (!visible(group) || group.closest("[hidden]")) return;
      var name = group.getAttribute("data-required-group");
      if (!valuesOf(name).length) fail(name, groupMessage(name));
    });
    Array.prototype.forEach.call(step.querySelectorAll("input[type=file]"), function (input) {
      if (!visible(input)) return;
      if (input.hasAttribute("data-required-file") && !input.files.length) fail(input.name, "Attach this document.");
    });
    if (n === 3 && emailState.exists && form.elements.email && emailState.path === currentPath() &&
        emailState.email === form.elements.email.value.trim().toLowerCase())
      fail("email", emailState.message || "We already have an application from this email.");
    if (n === 5 && currentPath() !== "associate") checkCertificates(fail);
    if (n === total) {
      var attest = form.elements.attest, sig = form.elements.signature_name;
      var norm = function (x) { return (x || "").trim().replace(/\s+/g, " ").toLowerCase(); };
      var full = (form.elements.first_name ? form.elements.first_name.value : "") + " " +
                 (form.elements.last_name ? form.elements.last_name.value : "");
      if (sig && sig.value.trim() && norm(sig.value) !== norm(full))
        fail("signature_name", "Type your name as you entered it in step 3: " + full.trim() + ".");
      if (!attest.checked) fail("attest", "Confirm that everything here is true and that we may verify it.");
    }
    if (problems.length) {
      var first = step.querySelector("[aria-invalid='true'], .error:not([hidden])");
      if (first) first.scrollIntoView({ behavior: "smooth", block: "center" });
      var f = step.querySelector("[aria-invalid='true']");
      if (f) f.focus({ preventScroll: true });
    }
    markStepper();
    return problems.length === 0;
  }
  function checkCertificates(fail) {
    if (valuesOf("instructor_stage")[0] === "not_certified" || !certs) return;
    var anyFile = false;
    certs.spots.forEach(function (spot) {
      var input = spot.querySelector("input[type=file]"), rows = spot.querySelectorAll(".cert-row-edit");
      if (!input.files.length) return;
      anyFile = true;
      if (spot.classList.contains("reading")) return fail(input.name, "Just a moment: we're still reading this file.");
      if (!rows.length) return fail(input.name, "Tell us what this certificate is: add its name and expiration date.");
      Array.prototype.forEach.call(rows, function (row) {
        var t = row.querySelector("[data-k=title]"), x = row.querySelector("[data-k=expires]");
        if (!t.value.trim()) { t.setAttribute("aria-invalid", "true"); fail(input.name, "Enter the name of each certificate."); }
        if (!x.value) { x.setAttribute("aria-invalid", "true"); fail(input.name, "Enter each certificate's expiration date."); }
      });
    });
    if (!anyFile) return fail("cert_1", "Upload at least one instructor certificate.");
    var rows = certs.rows();
    if (!rows.some(certs.current)) return fail("cert_1", "None of these is a current instructor certificate. Upload your " +
                                                         "instructor certificate (not a participant card).");
    if (!rows.some(certs.redCross)) { certs.gate.hidden = false; fail("cert_1", ""); }
  }
  function messageFor(el) {
    var label = form.querySelector("label[for='" + el.id + "']");
    var text = label ? label.childNodes[0].textContent.trim() : "this";
    if (el.tagName === "SELECT") return "Choose " + text.toLowerCase().replace(/\?$/, "") + ".";
    if (el.type === "number") return "Enter a number. Enter 0 if you have none.";
    return "Enter " + (/^[A-Z][a-z]/.test(text) ? text.charAt(0).toLowerCase() + text.slice(1) : text) + ".";
  }
  function groupMessage(name) {
    return {
      path: "Choose how you'd like to work with us.",
      business_status: "Tell us whether you already run a CPR training business.",
      call_times: "Choose when the Associate Partner Coordinator can call you.",
      instructor_stage: "Tell us where you are as an instructor.",
      certifying_orgs: "Choose at least one organization.",
      courses: "Choose the courses you're certified to teach.",
      long_term_goal: "Choose your long-term goal.",
      support_wanted: "Choose at least one."
    }[name] || "Choose an answer.";
  }

  /* ---------- Moving between steps ---------- */
  function show(n, focus) {
    var active = applyPath();
    n = Math.max(1, Math.min(total, n));
    while (active.indexOf(n) < 0 && n < total) n++;           // a step this path skips: the next one it has
    current = n;
    furthest = Math.max(furthest, current);
    var at = active.indexOf(current);
    steps.forEach(function (s, i) { s.classList.toggle("active", i === current - 1); });
    back.hidden = at <= 0;
    next.hidden = current === total;
    nav.classList.toggle("last", current === total);
    if (bar) bar.style.width = (at / Math.max(1, active.length - 1) * 100) + "%";
    if (counter) counter.textContent = "Step " + (at + 1) + " of " + active.length + " · " + names[current - 1];
    if (current === total) buildReview();
    if (current === 1) next.disabled = !!(videoGate && !videoGate.done);
    else next.disabled = false;
    markStepper();
    try { history.replaceState(null, "", "#step-" + current); } catch (e) {}
    if (focus !== false) {
      var h = steps[current - 1].querySelector("h2");
      h.setAttribute("tabindex", "-1"); h.focus({ preventScroll: true });
      if (embedded) {
        try { window.parent.postMessage({ type: "nbc-vendor-form-scroll" }, "*"); } catch (e) {}
      } else {
        document.querySelector(".vapply").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
    postHeight();
  }
  function markStepper() {
    stepLinks.forEach(function (li, i) {
      var n = i + 1;
      li.classList.toggle("current", n === current);
      li.classList.toggle("done", n < furthest && n !== current);
      li.classList.toggle("has-error", !!steps[i].querySelector(".error:not([hidden])"));
      if (n === current) li.setAttribute("aria-current", "step"); else li.removeAttribute("aria-current");
    });
  }
  function neighbour(dir) {
    var active = activeSteps(), at = active.indexOf(current);
    return active[Math.max(0, Math.min(active.length - 1, at + dir))] || current + dir;
  }
  next.addEventListener("click", function () { if (checkStep(current)) { show(neighbour(1)); saveDraft(); } });
  back.addEventListener("click", function () { show(neighbour(-1)); });
  stepLinks.forEach(function (li, i) {
    li.addEventListener("click", function () { if (i + 1 <= furthest) show(i + 1); });
  });

  /* ---------- Uploads ---------- */
  function fmtSize(b) { return b > 1048576 ? (b / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1024)) + " KB"; }
  var okTypes = /\.(pdf|jpe?g|png|heic|heif|webp)$/i, imageTypes = /\.(jpe?g|png|heic|heif|webp)$/i;
  function renderFiles(input) {
    var wrap = input.closest("[data-upload]"), list = wrap.querySelector(".file-list");
    list.innerHTML = "";
    Array.prototype.forEach.call(input.files, function (f, i) {
      var li = document.createElement("li");
      var name = document.createElement("span"); name.className = "name"; name.textContent = f.name;
      var size = document.createElement("span"); size.className = "size"; size.textContent = fmtSize(f.size);
      var look = document.createElement("button"); look.type = "button"; look.textContent = "Preview";
      look.className = "preview-file"; look.setAttribute("aria-label", "Preview " + f.name);
      look.addEventListener("click", function () { previewFile(f, look); });
      var rm = document.createElement("button"); rm.type = "button"; rm.textContent = "Remove";
      rm.setAttribute("aria-label", "Remove " + f.name);
      rm.addEventListener("click", function () { removeFile(input, i); });
      li.appendChild(name); li.appendChild(size); li.appendChild(look); li.appendChild(rm); list.appendChild(li);
    });
    wrap.classList.toggle("has-files", input.files.length > 0);
    var again = wrap.querySelector(".reattach"); if (again) again.hidden = input.files.length > 0;
    if (input.name === "doc_equipment_photo") preview(input);
    postHeight();
  }
  /* "Preview": the chosen file, shown from this device (nothing is uploaded until the form is sent). */
  var viewer = null, viewerUrl = null;
  function closeViewer() {
    if (!viewer) return;
    if (viewer.open) viewer.close();
  }
  function previewFile(file, opener) {
    if (!viewer) {
      viewer = document.createElement("dialog");
      viewer.className = "file-viewer";
      viewer.setAttribute("aria-labelledby", "file-viewer-title");
      viewer.innerHTML = '<div class="file-viewer-head"><strong id="file-viewer-title"></strong>' +
        '<a class="file-viewer-tab" target="_blank" rel="noopener">Open in a new tab<span class="sr-only"> (opens in a new tab)</span></a>' +
        '<button type="button" class="file-viewer-close">Close</button></div><div class="file-viewer-body"></div>';
      viewer.querySelector(".file-viewer-close").addEventListener("click", closeViewer);
      viewer.addEventListener("click", function (e) { if (e.target === viewer) closeViewer(); });
      viewer.addEventListener("close", function () {
        viewer.querySelector(".file-viewer-body").innerHTML = "";
        if (viewerUrl) { URL.revokeObjectURL(viewerUrl); viewerUrl = null; }
        if (viewer._opener && document.contains(viewer._opener)) viewer._opener.focus();
      });
      document.body.appendChild(viewer);
    }
    if (viewerUrl) URL.revokeObjectURL(viewerUrl);
    viewerUrl = URL.createObjectURL(file);
    viewer._opener = opener;
    viewer.querySelector("#file-viewer-title").textContent = file.name;
    var tab = viewer.querySelector(".file-viewer-tab"), body = viewer.querySelector(".file-viewer-body");
    body.innerHTML = "";
    var isPdf = file.type === "application/pdf" || /\.pdf$/i.test(file.name);
    var isImage = /^image\/(jpeg|png|webp|gif)$/.test(file.type) || /\.(jpe?g|png|webp)$/i.test(file.name);
    if (isPdf) {
      showPdf(file, body, viewerUrl);
    } else if (isImage) {
      var img = document.createElement("img"); img.alt = "Preview of " + file.name; img.src = viewerUrl;
      body.appendChild(img);
    } else {
      var note = document.createElement("p"); note.className = "file-viewer-note";
      note.textContent = "This browser can't show " + file.name + " (HEIC photos only open on some phones). " +
                         "It will still be sent with your application.";
      body.appendChild(note);
    }
    tab.href = viewerUrl; tab.hidden = !(isPdf || isImage);
    if (window.parent !== window) {        /* embedded on nationsbestcpr.com: the frame is as tall as the form, */
      var top = opener.getBoundingClientRect().top + window.pageYOffset;   /* so open it next to the file  */
      viewer.style.top = Math.max(8, top - 120) + "px";
      viewer.classList.add("in-frame");
    }
    if (viewer.showModal) viewer.showModal(); else viewer.setAttribute("open", "");
  }
  /* PDFs are drawn page by page with PDF.js (app/static/pdfjs-4.10.38, from this site), because phones
     like Android show nothing for a PDF inside the page; if it can't load, the browser's own viewer is used. */
  var pdfjs = null, MAX_PAGES = 10;
  function loadPdfjs() {
    if (pdfjs) return pdfjs;
    var base = SCRIPT_SRC.replace(/vendor-apply\.js.*$/, "pdfjs-4.10.38/");
    pdfjs = import(base + "pdf.min.js").then(function (lib) {
      lib = lib.getDocument ? lib : window.pdfjsLib;
      lib.GlobalWorkerOptions.workerSrc = base + "pdf.worker.min.js";
      return lib;
    });
    pdfjs.catch(function () { pdfjs = null; });
    return pdfjs;
  }
  function showPdf(file, body, url) {
    var note = document.createElement("p"); note.className = "file-viewer-note"; note.textContent = "Opening " + file.name + "…";
    body.appendChild(note);
    var fallback = function () {
      if (url !== viewerUrl) return;
      body.innerHTML = "";
      var frame = document.createElement("iframe"); frame.title = "Preview of " + file.name; frame.src = url;
      body.appendChild(frame);
    };
    if (!SCRIPT_SRC) { fallback(); return; }
    Promise.all([loadPdfjs(), file.arrayBuffer()]).then(function (got) {
      var lib = got[0];
      return lib.getDocument({ data: new Uint8Array(got[1]), isEvalSupported: false }).promise.then(function (pdf) {
        if (url !== viewerUrl) return;              /* closed, or another file opened meanwhile */
        body.innerHTML = "";
        var pages = document.createElement("div"); pages.className = "file-viewer-pages"; body.appendChild(pages);
        var width = Math.max(280, Math.min(body.clientWidth || 880, 880) - 32);
        var count = Math.min(pdf.numPages, MAX_PAGES), chain = Promise.resolve();
        for (var n = 1; n <= count; n++) {
          (function (n) {
            chain = chain.then(function () {
              if (url !== viewerUrl) return;
              return pdf.getPage(n).then(function (page) {
                var base = page.getViewport({ scale: 1 }), ratio = window.devicePixelRatio || 1;
                var vp = page.getViewport({ scale: (width / base.width) * ratio });
                var canvas = document.createElement("canvas");
                canvas.width = Math.floor(vp.width); canvas.height = Math.floor(vp.height);
                canvas.style.width = width + "px";
                canvas.setAttribute("role", "img");
                canvas.setAttribute("aria-label", "Page " + n + " of " + pdf.numPages + " of " + file.name);
                pages.appendChild(canvas);
                return page.render({ canvasContext: canvas.getContext("2d"), viewport: vp }).promise;
              });
            });
          })(n);
        }
        return chain.then(function () {
          if (pdf.numPages > count && url === viewerUrl) {
            var more = document.createElement("p"); more.className = "file-viewer-more";
            more.textContent = "Showing the first " + count + " of " + pdf.numPages + " pages. Open it in a new tab to see them all.";
            pages.appendChild(more);
          }
        });
      });
    }).catch(fallback);
  }
  function removeFile(input, index) {
    if (window.DataTransfer) {
      var dt = new DataTransfer();
      Array.prototype.forEach.call(input.files, function (f, i) { if (i !== index) dt.items.add(f); });
      input.files = dt.files;
    } else { input.value = ""; }
    renderFiles(input);
  }
  function validateFiles(input) {
    var max = parseInt(input.getAttribute("data-max-files") || "1", 10);
    var imagesOnly = input.hasAttribute("data-images-only"), problem = "";
    if (input.files.length > max) problem = "Attach at most " + max + " file" + (max > 1 ? "s" : "") + " here.";
    Array.prototype.forEach.call(input.files, function (f) {
      if (problem) return;
      if (f.size > MAX_BYTES) problem = f.name + " is over 10 MB. Take a smaller photo or save a smaller PDF.";
      else if (!(imagesOnly ? imageTypes : okTypes).test(f.name) && !(imagesOnly ? /^image\//.test(f.type) : /^(image\/|application\/pdf)/.test(f.type)))
        problem = imagesOnly ? f.name + " isn't a photo. Upload a JPG, PNG or HEIC photo." : f.name + " isn't a PDF or a photo.";
    });
    if (problem) { input.value = ""; }
    setError(input.name, problem);
    renderFiles(input);
  }
  function preview(input) {
    var box = form.querySelector(".photo-preview"), img = box && box.querySelector("img");
    if (!img) return;
    var f = input.files[0];
    if (!f || !/^image\/(jpeg|png|webp|gif)$/.test(f.type)) { box.hidden = true; return; }
    if (img.src) URL.revokeObjectURL(img.src);
    img.src = URL.createObjectURL(f); box.hidden = false;
  }
  Array.prototype.forEach.call(form.querySelectorAll("input[type=file]"), function (input) {
    input.addEventListener("change", function () { validateFiles(input); });
    var drop = input.closest("[data-upload]").querySelector(".drop");
    ["dragenter", "dragover"].forEach(function (ev) {
      drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add("over"); });
    });
    ["dragleave", "drop"].forEach(function (ev) {
      drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove("over"); });
    });
    drop.addEventListener("drop", function (e) {
      if (e.dataTransfer && e.dataTransfer.files.length) { input.files = e.dataTransfer.files; validateFiles(input); }
    });
  });

  /* ---------- Equipment counters ---------- */
  /* ---------- Certificates: read each file as it's chosen; the applicant checks and corrects what was read ---------- */
  var certs = null, certBox = form.querySelector(".cert-uploads");
  if (certBox) {
    var tpl = document.getElementById("cert-row"), rowSeq = 0, today = new Date().toISOString().slice(0, 10);
    var rule = certBox.getAttribute("data-red-cross-rule"), rclc = form.querySelector(".rclc-email");
    certs = {
      spots: Array.prototype.slice.call(certBox.querySelectorAll("[data-cert-spot]")),
      gate: certBox.querySelector(".bridge-gate"),
      rows: function () {
        return Array.prototype.map.call(certBox.querySelectorAll(".cert-row-edit"), function (r) {
          var g = function (k) { return r.querySelector("[data-k=" + k + "]").value; };
          return { title: g("title"), org: g("org"), level: g("level"), expires: g("expires"), discipline: g("discipline"),
                   name: g("name"), issued: g("issued"), version: g("version"), number: g("number") };
        });
      },
      current: function (r) { return (r.level === "instructor" || r.level === "instructor_trainer") && r.expires >= today; },
      redCross: function (r) { return r.org === "ARC" && certs.current(r) && (rule !== "fa_cpr_aed" || r.discipline === "fa_cpr_aed"); }
    };
    var status = function (spot, text, kind) {
      var p = spot.querySelector(".cert-status");
      p.textContent = text || ""; p.hidden = !text; p.className = "cert-status small " + (kind || "");
    };
    var refresh = function () {
      var rows = certs.rows(), path = currentPath();
      var arc = path === "associate" ? valuesOf("certifying_orgs").indexOf("ARC") >= 0 : rows.some(function (r) { return r.org === "ARC"; });
      if (rclc) {
        rclc.hidden = !arc || valuesOf("instructor_stage")[0] === "not_certified";
        Array.prototype.forEach.call(rclc.querySelectorAll("input"), function (i) { i.disabled = rclc.hidden; });
      }
      Array.prototype.forEach.call(certBox.querySelectorAll(".cert-row-edit"), nameCheck);
      var filled = rows.filter(function (r) { return r.title && r.expires; });
      certs.gate.hidden = path === "associate" || !filled.length || filled.some(certs.redCross) || !filled.some(certs.current);
      postHeight();
    };
    /* The name printed on a certificate should be the applicant's own (step 3): say so before they send, so a
       typo or a married name is sorted out now rather than failing the check later. */
    var squash = function (v) { return (v || "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[^a-z]/g, ""); };
    var nameCheck = function (node) {
      var warn = node.querySelector(".cert-warn"), typed = node.querySelector("[data-k=name]").value;
      var first = form.elements.first_name ? form.elements.first_name.value : "", last = form.elements.last_name ? form.elements.last_name.value : "";
      var a = squash(typed), f = squash(first), l = squash(last);
      var ok = !a || !f || !l || (a.indexOf(f) >= 0 && a.indexOf(l) >= 0) || a === squash(first + last);
      warn.textContent = ok ? "" : "The name on this certificate (" + typed + ") doesn't match the name on your application (" +
        (first + " " + last).trim() + "). Fix it here if it was read wrong; if your name has changed, contact Vendor Relations.";
      warn.hidden = ok;
    };
    var flagFor = function (c) {
      if (c.level === "provider") return "This is a participant certificate: it doesn't count as an instructor certificate.";
      if (c.expiration_date && c.expiration_date < today) return "This one has expired, so it doesn't count.";
      return "";
    };
    var addRow = function (spot, c) {
      c = c || {};
      var i = spot.getAttribute("data-cert-spot"), node = tpl.content.firstElementChild.cloneNode(true);
      rowSeq += 1;
      Array.prototype.forEach.call(node.querySelectorAll("[data-k]"), function (el) {
        var k = el.getAttribute("data-k");
        el.name = "cert_" + i + "_" + k; el.id = "f-cert_" + i + "_" + k + "_" + rowSeq;
        var lab = el.parentNode.querySelector("label"); if (lab) lab.setAttribute("for", el.id);
      });
      var set = function (k, v) { var el = node.querySelector("[data-k=" + k + "]"); if (v) el.value = v; };
      set("title", c.title); set("expires", (c.expiration_date || "").slice(0, 10)); set("discipline", c.discipline);
      set("name", c.person_name); set("issued", (c.issue_date || "").slice(0, 10)); set("version", c.version);
      set("number", c.certificate_number);
      var org = node.querySelector("[data-k=org]");
      org.value = ["ARC", "AHA", "HSI"].indexOf(c.organization) >= 0 ? c.organization : (c.organization ? "other" : "ARC");
      var level = node.querySelector("[data-k=level]");
      level.value = c.level && c.level !== "unknown" ? c.level : (c.title ? "unknown" : "instructor");
      var flag = flagFor(c), fp = node.querySelector(".cert-flag");
      if (flag) { fp.textContent = flag; fp.hidden = false; }
      node.querySelector("[data-cert-remove]").addEventListener("click", function () { node.remove(); refresh(); });
      node.querySelector("[data-k=name]").addEventListener("input", function () { nameCheck(node); });
      Array.prototype.forEach.call(node.querySelectorAll("input, select"), function (el) {
        el.addEventListener("change", function () { el.removeAttribute("aria-invalid"); refresh(); });
      });
      spot.querySelector(".cert-rows").appendChild(node);
    };
    var pending = [];
    var read = function (spot) {
      var input = spot.querySelector("input[type=file]"), box = spot.querySelector(".cert-rows");
      box.innerHTML = ""; status(spot, "");
      if (!input.files.length) return refresh();
      var consent = form.elements.documents_consent;
      if (consent && !consent.checked) {
        if (pending.indexOf(spot) < 0) pending.push(spot);
        status(spot, "Tick the box above about how your documents are handled, and we'll read this file.", "warn");
        return refresh();
      }
      spot.classList.add("reading");
      status(spot, "Reading your certificate…", "wait");
      var fd = new FormData();
      fd.append("csrf_token", form.elements.csrf_token.value);
      fd.append("documents_consent", "yes");
      fd.append("email", form.elements.email ? form.elements.email.value : "");
      fd.append("file", input.files[0]);
      fetch(certBox.getAttribute("data-read-url"), { method: "POST", body: fd, credentials: "same-origin",
                                                      headers: { "X-Requested-With": "fetch" } })
        .then(function (r) { return r.json(); })
        .then(function (res) {
          if (!res.ok) { status(spot, res.error, "bad"); return; }
          if (res.manual || !res.certificates.length) { status(spot, res.message, "warn"); addRow(spot, {}); return; }
          var n = res.certificates.length;
          status(spot, "We found " + n + " certificate" + (n > 1 ? "s" : "") + " in this file. Check the details and fix anything that's wrong.", "ok");
          res.certificates.forEach(function (c) { addRow(spot, c); });
        })
        .catch(function () { status(spot, "We couldn't read this file just now. Type in what it says.", "warn"); addRow(spot, {}); })
        .then(function () { spot.classList.remove("reading"); refresh(); });
    };
    certs.spots.forEach(function (spot) {
      spot.querySelector("input[type=file]").addEventListener("change", function () { read(spot); });
    });
    if (form.elements.documents_consent) form.elements.documents_consent.addEventListener("change", function () {
      if (!this.checked) return;
      pending.splice(0).forEach(read);
    });
    var more = certBox.querySelector("[data-cert-more]");
    if (more) more.addEventListener("click", function () {
      var nextSpot = certBox.querySelector("[data-cert-spot][data-more][hidden]");
      if (nextSpot) { nextSpot.hidden = false; nextSpot.querySelector(".drop").focus && nextSpot.querySelector("input[type=file]").focus(); }
      if (!certBox.querySelector("[data-cert-spot][data-more][hidden]")) more.hidden = true;
      postHeight();
    });
    form.addEventListener("change", function (e) {
      if (e.target && (e.target.name === "path" || e.target.name === "certifying_orgs" || e.target.name === "instructor_stage")) refresh();
    });
    refresh();
  }

  Array.prototype.forEach.call(form.querySelectorAll("[data-counter]"), function (box) {
    var input = box.querySelector("input"), need = parseInt(box.getAttribute("data-need") || "0", 10);
    var badge = box.querySelector(".need-badge");
    function update() {
      if (!need) return;
      var v = parseInt(input.value, 10);
      var met = !isNaN(v) && v >= need;
      box.classList.toggle("met", met);
      if (badge) badge.textContent = input.value === "" ? "" : met ? "✓ Enough" : "Vendors need at least " + need;
    }
    Array.prototype.forEach.call(box.querySelectorAll("[data-delta]"), function (b) {
      b.addEventListener("click", function () {
        var v = parseInt(input.value, 10); if (isNaN(v)) v = 0;
        input.value = Math.max(0, Math.min(99, v + parseInt(b.getAttribute("data-delta"), 10)));
        input.dispatchEvent(new Event("input", { bubbles: true }));
      });
    });
    input.addEventListener("input", update); update();
  });

  /* ---------- Character count ---------- */
  Array.prototype.forEach.call(form.querySelectorAll("[data-count-for]"), function (c) {
    var t = document.getElementById(c.getAttribute("data-count-for"));
    function upd() { c.textContent = t.value.length + " / " + t.maxLength; }
    t.addEventListener("input", upd); upd();
  });

  /* ---------- Review ---------- */
  function label(el) {
    var l = el.closest(".tile, .chip");
    if (l) { var s = l.querySelector("strong") || l.querySelector("span"); return s ? s.textContent.trim() : el.value; }
    if (el.tagName === "SELECT") return el.options[el.selectedIndex] ? el.options[el.selectedIndex].text : "";
    return el.value;
  }
  function buildReview() {
    var out = document.getElementById("review");
    out.innerHTML = "";
    steps.slice(1, total - 1).filter(inPath).forEach(function (step) {
      var n = parseInt(step.getAttribute("data-step"), 10);
      var block = document.createElement("section"); block.className = "review-block";
      var head = document.createElement("header");
      var h = document.createElement("h3"); h.textContent = names[n - 1];
      var edit = document.createElement("button"); edit.type = "button"; edit.className = "edit-link"; edit.textContent = "Edit";
      edit.setAttribute("aria-label", "Edit " + names[n - 1]);
      edit.addEventListener("click", function () { show(n); });
      head.appendChild(h); head.appendChild(edit); block.appendChild(head);
      var dl = document.createElement("dl"), rows = {};
      Array.prototype.forEach.call(step.querySelectorAll("input, select, textarea"), function (el) {
        if (el.disabled || el.type === "hidden" || el.type === "password" || el.name === "website" || !el.name ||
            el.name === "handbook_read") return;
        if (el.closest(".cert-spot")) return;        // certificates: one line each, below
        if (el.name === "documents_consent") { if (el.checked) rows["How we handle your documents"] = ["Agreed"]; return; }
        var key = fieldTitle(el), value = null;
        if (el.type === "file") value = Array.prototype.map.call(el.files, function (f) { return f.name; }).join(", ");
        else if (el.type === "radio" || el.type === "checkbox") { if (el.checked) value = label(el); else { rows[key] = rows[key] || []; return; } }
        else value = el.tagName === "SELECT" ? label(el) : el.value;
        rows[key] = rows[key] || [];
        if (value) rows[key].push(value);
      });
      if (certs && step.contains(certBox)) {
        var orgName = function (v) { return { ARC: "Red Cross", AHA: "American Heart", HSI: "HSI" }[v] || "Other"; };
        var levelName = function (v) { return { instructor: "Instructor", instructor_trainer: "Instructor Trainer",
                                                provider: "Participant", unknown: "Level not shown" }[v] || v; };
        var fmt = function (d) { return d ? new Date(d + "T12:00:00").toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" }) : ""; };
        certs.rows().filter(function (r) { return r.title || r.expires; }).forEach(function (r, i) {
          var bits = [orgName(r.org), levelName(r.level)];
          if (r.version) bits.push(r.version);
          if (r.name) bits.push("Name: " + r.name);
          if (r.issued) bits.push("Issued " + fmt(r.issued));
          if (r.expires) bits.push("Expires " + fmt(r.expires));
          if (r.number) bits.push("ID " + r.number);
          rows["Certificate " + (i + 1) + ": " + (r.title || "untitled")] = [bits.join(" · ")];
        });
        var files = certs.spots.map(function (sp) { return sp.querySelector("input[type=file]"); })
          .filter(function (f) { return f.files.length; }).map(function (f) { return f.files[0].name; });
        if (files.length) rows["Certificate files"] = [files.join(", ")];
      }
      Object.keys(rows).forEach(function (k) {
        var dt = document.createElement("dt"), dd = document.createElement("dd");
        dt.textContent = k;
        if (rows[k].length) dd.textContent = rows[k].join(", ");
        else { dd.textContent = "—"; }
        dl.appendChild(dt); dl.appendChild(dd);
      });
      block.appendChild(dl); out.appendChild(block);
    });
  }
  function fieldTitle(el) {
    var fs = el.closest("fieldset"); if (fs && fs.querySelector("legend")) return fs.querySelector("legend").textContent.trim();
    var up = el.closest("[data-upload]"); if (up) return up.querySelector(".label").childNodes[0].textContent.trim();
    var l = form.querySelector("label[for='" + el.id + "']");
    return l ? l.childNodes[0].textContent.trim() : el.name;
  }

  /* ---------- Already applied? Asked as soon as the email is typed (step 3) ---------- */
  var emailState = { email: "", path: "", exists: false, message: "" };
  var existsBox = document.getElementById("email-exists"), testBox = document.getElementById("email-test-data");
  function showEmailState(exists, testData) {
    if (existsBox) existsBox.hidden = !exists;
    if (testBox) testBox.hidden = !testData;
    postHeight();
  }
  var checkUrl = form.getAttribute("data-email-check"), emailField = form.elements.email, emailTimer = null;
  function checkEmail() {
    if (!checkUrl || !emailField || !window.fetch) return;
    var email = emailField.value.trim().toLowerCase(), path = currentPath();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { emailState = { email: email, path: path, exists: false }; showEmailState(false, false); return; }
    fetch(checkUrl + "?email=" + encodeURIComponent(email) + "&path=" + encodeURIComponent(path), { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (emailField.value.trim().toLowerCase() !== email || currentPath() !== path) return;   // changed since
        emailState = { email: email, path: path, exists: !!res.exists, message: res.message || "" };
        showEmailState(!!res.exists, !!res.test_data);
        var detail = document.getElementById("email-exists-detail");
        if (detail) detail.textContent = res.message || "";
        if (res.exists) setError("email", res.message || "We already have an application from this email.");
        else if (errorBox("email") && /already have an? .*application/.test(errorBox("email").textContent)) setError("email", "");
      })
      .catch(function () {});
  }
  if (emailField) {
    emailField.addEventListener("input", function () { clearTimeout(emailTimer); emailTimer = setTimeout(checkEmail, 700); });
    emailField.addEventListener("change", checkEmail);
    Array.prototype.forEach.call(form.querySelectorAll("input[name=path]"), function (r) {
      r.addEventListener("change", function () { if (emailField.value) checkEmail(); });
    });
    if (emailField.value) checkEmail();
  }

  /* ---------- Draft kept on this device (answers only, never files) ---------- */
  var saveTimer = null;
  function saveDraft() {
    try {
      var data = {};
      Array.prototype.forEach.call(form.elements, function (el) {
        if (!el.name || el.type === "file" || el.type === "hidden" || el.type === "password" || el.name === "website" ||
            el.name === "attest") return;
        if (el.type === "radio" || el.type === "checkbox") { if (el.checked) (data[el.name] = data[el.name] || []).push(el.value); }
        else data[el.name] = el.value;
      });
      data._step = furthest;
      localStorage.setItem(DRAFT_KEY, JSON.stringify(data));
      if (savedNote) { savedNote.textContent = "Answers saved on this device"; }
    } catch (e) {}
  }
  function loadDraft() {
    var data;
    try { data = JSON.parse(localStorage.getItem(DRAFT_KEY) || "null"); } catch (e) { data = null; }
    if (!data) return 0;
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name || !(el.name in data) || el.type === "file" || el.type === "hidden") return;
      var v = data[el.name];
      if (el.type === "radio" || el.type === "checkbox") el.checked = Array.isArray(v) && v.indexOf(el.value) >= 0;
      else if (typeof v === "string" && !el.value) el.value = v;
    });
    return data._step || 0;
  }
  form.addEventListener("input", function () { clearTimeout(saveTimer); saveTimer = setTimeout(saveDraft, 600); });
  form.addEventListener("change", function (e) {
    applyRules();
    if (e.target.name === "path") show(current, false);          // the step count follows the path
    if (e.target.name && e.target.type !== "file") setError(e.target.getAttribute("data-required-group") || e.target.name, "");
    var group = e.target.closest("[data-required-group]");
    if (group) setError(group.getAttribute("data-required-group"), "");
    markStepper();
  });

  /* ---------- Intro video gate ---------- */
  var videoBox = form.querySelector(".video");
  var watched = document.getElementById("f-video_watched");
  if (videoBox) {
    videoGate = { done: watched.value === "1" };
    var state = form.querySelector(".video-state");
    var finish = function () {
      videoGate.done = true; watched.value = "1";
      if (state) { state.textContent = "✓ Thanks for watching. Continue when you're ready."; state.classList.add("done"); }
      if (current === 1) next.disabled = false;
    };
    if (videoGate.done) finish();
    var kind = videoBox.getAttribute("data-video"), id = videoBox.getAttribute("data-video-id");
    if (kind === "file") {
      videoBox.querySelector("video").addEventListener("ended", finish);
    } else if (kind === "youtube") {
      window.onYouTubeIframeAPIReady = function () {
        new YT.Player("intro-player", { videoId: id, playerVars: { rel: 0, modestbranding: 1, playsinline: 1 },
          events: { onStateChange: function (e) { if (e.data === 0) finish(); } } });
      };
      var s = document.createElement("script"); s.src = "https://www.youtube.com/iframe_api"; document.head.appendChild(s);
    } else if (kind === "vimeo") {
      var frame = document.createElement("iframe");
      frame.src = "https://player.vimeo.com/video/" + id + "?dnt=1";
      frame.allow = "autoplay; fullscreen; picture-in-picture"; frame.title = "Becoming an NBC vendor";
      document.getElementById("intro-player").appendChild(frame);
      var vs = document.createElement("script"); vs.src = "https://player.vimeo.com/api/player.js";
      vs.onload = function () { new Vimeo.Player(frame).on("ended", finish); };
      document.head.appendChild(vs);
    }
  }

  /* ---------- Sending ---------- */
  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var todo = activeSteps();
    for (var k = 0; k < todo.length; k++) {
      if (!checkStep(todo[k])) { show(todo[k]); checkStep(todo[k]); return; }
    }
    var box = form.querySelector(".upload-progress"), pbar = box.querySelector(".progress-bar"), note = box.querySelector("p");
    box.hidden = false; submit.disabled = true; back.disabled = true;
    var xhr = new XMLHttpRequest();
    xhr.open("POST", form.action);
    xhr.setRequestHeader("X-Requested-With", "fetch");
    xhr.upload.addEventListener("progress", function (ev) {
      if (!ev.lengthComputable) return;
      var pct = Math.round(ev.loaded / ev.total * 100);
      pbar.style.width = pct + "%";
      note.textContent = pct < 100 ? "Uploading your documents… " + pct + "%" : "Saving your application…";
    });
    xhr.onload = function () {
      var res = null;
      try { res = JSON.parse(xhr.responseText); } catch (err) {}
      if (xhr.status === 200 && res && res.ok) {
        try { localStorage.removeItem(DRAFT_KEY); } catch (err) {}
        note.textContent = "Sent!"; window.location.href = res.redirect; return;
      }
      submit.disabled = false; back.disabled = false; box.hidden = true;
      if (res && res.errors) {
        var first = null;
        Object.keys(res.errors).forEach(function (name) {
          setError(name, res.errors[name]);
          if (name === "email" && /already have an? .*application/.test(res.errors[name])) showEmailState(true, false);
          var s = stepOf(name); if (s && (first === null || s < first)) first = s;
        });
        markStepper();
        if (first) show(first);
      } else if (xhr.status === 413) {
        alert("Those files are too big together. Each file can be up to 10 MB. Take smaller photos or save smaller PDFs.");
      } else if (xhr.status === 400) {
        alert("This form expired. Your answers are saved: reload the page, attach your files again and send.");
      } else {
        alert("We couldn't send your application. Check your connection and try again. Your answers are saved on this device.");
      }
    };
    xhr.onerror = function () {
      submit.disabled = false; back.disabled = false; box.hidden = true;
      alert("We couldn't reach our server. Check your connection and try again. Your answers are saved on this device.");
    };
    xhr.send(new FormData(form));
  });

  /* ---------- Start ---------- */
  var hadServerErrors = !!document.getElementById("server-errors");
  var resumeAt = hadServerErrors ? 0 : loadDraft();
  applyRules();
  var startAt = 1;
  if (hadServerErrors) {
    var firstErr = form.querySelector(".error:not([hidden])");
    var s = firstErr && firstErr.closest(".vstep");
    if (s) startAt = parseInt(s.getAttribute("data-step"), 10);
    furthest = total;
  } else {
    var hash = (window.location.hash.match(/^#step-(\d+)$/) || [])[1];
    furthest = Math.max(1, Math.min(total, resumeAt || 1));
    startAt = hash ? Math.min(parseInt(hash, 10), furthest) : 1;
    if (resumeAt > 1 && savedNote) savedNote.textContent = "Welcome back: your answers were saved on this device";
  }

  /* ---------- Demo: "Fill with test data" (test site only; the server leaves the buttons out on the live site) ----
     One fictional applicant per path, so test applications are easy to tell apart. Each step fills in the
     applicant of the path chosen in step 2 and attaches their matching test documents
     (/become-a-vendor/demo-files/), so names and dates agree across steps and with the documents:
       Vendor instructor             Jordan Ellis, Richmond, VA (Red Cross FA/CPR/AED and BLS instructor)
       Vendor + Associate Partner    Renee Carter, Norfolk, VA (Red Cross Instructor Trainer, runs a CPR business)
       Associate Partner only        Marcus Webb, Charlotte, NC (AHA instructor, no uploads on this path)
     Sending a test applicant again replaces their earlier test application. */
  var demoBase = form.getAttribute("data-demo-files");
  if (demoBase) {
    var PASSWORD = "TestDemo2026!";
    var PEOPLE = {
      vendor: {
        3: { first_name: "Jordan", last_name: "Ellis", email: "jordan.ellis.demo@example.com", phone: "(804) 555-0173",
             heard_from: "Search engine", password: PASSWORD, password_confirm: PASSWORD },
        4: { address_line1: "1418 Carrington Lane", address_line2: "", city: "Richmond", state_code: "VA",
             postal_code: "23225", will_drive_two_hours: "yes" },
        5: { instructor_stage: "part_time_years", documents_consent: "yes",
             files: { cert_1: ["01_Step5_ARC_FA-CPR-AED_Instructor_Certificate.pdf"],
                      cert_2: ["02_Step5_ARC_BLS_Instructor_Certificate.pdf"] },
             after: { red_cross_login_email: "@email" } },
        6: { adult_manikins: "4", infant_manikins: "4", aed_trainers: "4", limb_trainers: "4", adult_bvms: "2",
             infant_bvms: "2", has_laptop_hdmi: "yes", has_printer: "yes",
             files: { doc_equipment_photo: ["04_Step6_Equipment_Photo.jpg"] } },
        7: { handbook_read: "yes",
             files: { doc_resume: ["05_Step7_Resume.pdf"],
                      doc_drivers_license: ["06_Step7_Drivers_License_Front.jpg", "07_Step7_Drivers_License_Back.jpg"],
                      doc_background_check: ["08_Step7_Background_Check_Report.pdf"],
                      doc_w9: ["09_Step7_W-9.pdf"],
                      doc_liability_insurance: ["10_Step7_Liability_Insurance_Certificate_optional.pdf"],
                      doc_responsibilities_agreement: ["11_Step7_Professional_Responsibilities_Agreement_Signed.pdf"] } },
        9: { long_term_goal: "Subcontracting: teaching for other CPR businesses",
             support_wanted: ["Just send me teaching opportunities", "Help issuing certifications and setting up classes"],
             background: "I became an instructor after volunteering as a firefighter and EMT, where I trained new " +
                         "members in CPR and AED use. I have taught Red Cross First Aid/CPR/AED and BLS classes " +
                         "part-time since 2020 for community groups, parents and urgent care staff, about 1,100 " +
                         "students so far." }
      },
      vendor_associate: {
        3: { first_name: "Renee", last_name: "Carter", email: "renee.carter.demo@example.com", phone: "(757) 555-0142",
             heard_from: "LinkedIn", password: PASSWORD, password_confirm: PASSWORD },
        4: { address_line1: "2207 Colley Avenue", address_line2: "", city: "Norfolk", state_code: "VA",
             postal_code: "23517", will_drive_two_hours: "yes" },
        5: { instructor_stage: "full_time", documents_consent: "yes",
             files: { cert_1: ["RC_01_Step5_ARC_FA-CPR-AED_Instructor_Certificate.pdf"],
                      cert_2: ["RC_02_Step5_ARC_FA-CPR-AED_Instructor_Trainer_Certificate.pdf"] },
             after: { red_cross_login_email: "@email" } },
        6: { adult_manikins: "4", infant_manikins: "4", aed_trainers: "4", limb_trainers: "4", adult_bvms: "0",
             infant_bvms: "0", has_laptop_hdmi: "yes", has_printer: "yes",
             files: { doc_equipment_photo: ["04_Step6_Equipment_Photo.jpg"] } },
        7: { handbook_read: "yes",
             files: { doc_resume: ["RC_05_Step7_Resume.pdf"],
                      doc_drivers_license: ["RC_06_Step7_Drivers_License_Front.jpg", "RC_07_Step7_Drivers_License_Back.jpg"],
                      doc_background_check: ["RC_08_Step7_Background_Check_Report.pdf"],
                      doc_w9: ["RC_09_Step7_W-9.pdf"],
                      doc_liability_insurance: ["RC_10_Step7_Liability_Insurance_Certificate_optional.pdf"],
                      doc_responsibilities_agreement: ["RC_11_Step7_Professional_Responsibilities_Agreement_Signed.pdf"] } },
        8: { business_name: "Carter Lifesaving Academy LLC", business_website: "carterlifesaving.example.com",
             business_status: "running", yearly_students: "500_1999", call_times: ["afternoons"],
             certs_last_year: "640", liability_insurance: "yes", red_cross_instructor: "yes",
             growth_support: "marketing",
             associate_questions: "Test data: how do Associate Partners order Red Cross certificates for their own classes?" },
        9: { long_term_goal: "A full-time CPR business",
             support_wanted: ["Group mastermind meetings", "Coaching from an expert in the CPR business"],
             background: "I have taught CPR full-time since 2017 and became a Red Cross Instructor Trainer in 2022. " +
                         "My business, Carter Lifesaving Academy, certifies about 900 childcare workers, coaches " +
                         "and volunteers a year across Hampton Roads, and I'd like to grow it with NBC." }
      },
      associate: {
        3: { first_name: "Marcus", last_name: "Webb", email: "marcus.webb.demo@example.com", phone: "(704) 555-0188",
             heard_from: "Referral", password: PASSWORD, password_confirm: PASSWORD },
        4: { address_line1: "915 Hawthorne Lane", address_line2: "", city: "Charlotte", state_code: "NC",
             postal_code: "28204", will_drive_two_hours: "no" },
        5: { instructor_stage: "full_time", certifying_orgs: ["AHA"], courses: ["BLS", "ACLS", "PALS"] },
        // (Associate only: no uploads; AHA, so the Red Cross Instructor Bridge comes up on the call)
        8: { business_name: "Queen City CPR LLC", business_website: "queencitycpr.example.com",
             business_status: "running", yearly_students: "2000_plus", call_times: ["mornings"],
             certs_last_year: "", liability_insurance: "by_agreement", red_cross_instructor: "will_bridge",
             growth_support: "group_calls",
             associate_questions: "Test data: we teach AHA today. What does moving our classes to the Red Cross look like?" }
      }
    };
    var COMMON = { 1: { video: true }, 2: { path: "@keep:vendor_associate" },
                   10: { attest: "yes", responsibilities_agree: "yes", associate_terms_agree: "yes",
                         signature_name: "@name", sms_transactional: "yes" } };
    var chosenPath = function () {
      var p = valuesOf("path")[0];
      return PEOPLE[p] ? p : "vendor_associate";
    };
    var demoFor = function (n) { return COMMON[n] || PEOPLE[chosenPath()][n] || {}; };
    var DEMO_EMAIL = function () { return PEOPLE[chosenPath()][3].email; };
    var setValue = function (name, value) {
      var els = form.elements[name];
      if (!els) return;
      if (value === "@email") value = (form.elements.email && form.elements.email.value) || DEMO_EMAIL();
      if (value === "@name") value = ((form.elements.first_name || {}).value || "") + " " + ((form.elements.last_name || {}).value || "");
      if (typeof value === "string" && value.indexOf("@keep:") === 0) value = valuesOf(name)[0] || value.slice(6);
      var list = (els.length !== undefined && els.tagName !== "SELECT") ? Array.prototype.slice.call(els) : [els];
      var want = Array.isArray(value) ? value : [value];
      list.forEach(function (el) {
        if (el.type === "radio" || el.type === "checkbox") el.checked = want.indexOf(el.value) >= 0;
        else el.value = want[0];
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
      applyRules();                         // so the fields a choice reveals are there for the next value
    };
    var attach = function (name, files) {
      var input = form.elements[name];
      if (!input || !window.DataTransfer) return Promise.resolve();
      return Promise.all(files.map(function (f) {
        return fetch(demoBase + encodeURIComponent(f)).then(function (r) {
          if (!r.ok) throw new Error(f);
          return r.blob();
        }).then(function (b) {
          return new File([b], f, { type: /\.jpg$/.test(f) ? "image/jpeg" : "application/pdf" });
        });
      })).then(function (made) {
        var dt = new DataTransfer();
        made.forEach(function (file) { dt.items.add(file); });
        input.files = dt.files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      });
    };
    var fillStep = function (n, button) {
      var data = demoFor(n);
      if (data.video && typeof finish === "function") finish();
      if (n === 3 && !form.elements.demo) {           // tells the server this is the test applicant
        var mark = document.createElement("input"); mark.type = "hidden"; mark.name = "demo"; mark.value = "1";
        form.appendChild(mark);
      }
      Object.keys(data).forEach(function (k) { if (k !== "files" && k !== "video" && k !== "after") setValue(k, data[k]); });
      var jobs = Object.keys(data.files || {}).map(function (k) { return attach(k, data.files[k]); });
      if (data.after) jobs = [Promise.all(jobs).then(function () {      // fields a reading reveals
        return new Promise(function (done) {
          var wait = function () {
            if (form.querySelector(".cert-spot.reading")) return setTimeout(wait, 400);
            Object.keys(data.after).forEach(function (k) { setValue(k, data.after[k]); });
            if (certs) Array.prototype.forEach.call(document.querySelectorAll(".rclc-email input"), function (i) { i.disabled = false; });
            done();
          };
          setTimeout(wait, 400);
        });
      })];
      button.disabled = true; button.textContent = jobs.length ? "Attaching test files…" : "Filled";
      Promise.all(jobs).then(function () {
        button.textContent = "Filled with test data"; button.disabled = false;
        clearErrors(steps[n - 1]); applyRules(); markStepper(); saveDraft();
        if (n === total) buildReview();
      }, function () {
        button.textContent = "Couldn't attach a test file. Try again"; button.disabled = false;
      });
    };
    Array.prototype.forEach.call(form.querySelectorAll("[data-demo-fill]"), function (b) {
      b.hidden = false;
      b.addEventListener("click", function () { fillStep(parseInt(b.getAttribute("data-demo-fill"), 10), b); });
    });
  }
  show(startAt, false);
})();
