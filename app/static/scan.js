/* v5.2 BOL / document scanner for the driver app. Everything happens on the phone:
   - the camera (rear, highest resolution the phone gives) with the page edges found live (OpenCV);
   - Auto: the page is taken when it's held still ~1 second; or the round button;
   - each page is straightened (perspective), cropped and cleaned: shadows off, white paper, dark text
     (Clean B&W = default; Color / Gray for stamps and signatures; Photos = plain color photos, nothing changed);
   - blurry / dark pages are flagged before sending; corners can be moved by hand (with a magnifier);
   - pages are sent as JPEGs (~2200 px long side); the server joins them into one PDF.
   If the send fails (no signal), it waits on the phone (outbox.js) and goes by itself later. */
(function () {
  'use strict';
  var root = document.getElementById('scan');
  if (!root) return;
  var CFG = JSON.parse(root.getAttribute('data-cfg'));
  // v5.2.1 quality: pages come out at 3000 px on the long side (~270 dpi on a letter page), one JPEG at high quality
  var LONG = 3000, KEEP = 4200, DETECT = 480, JPEG_Q = 0.92;
  var IOS = /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var $ = function (sel, el) { return (el || root).querySelector(sel); };
  var $$ = function (sel, el) { return Array.prototype.slice.call((el || root).querySelectorAll(sel)); };

  var S = {pages: [], cur: 0, photo: false, auto: true, stream: null, track: null, loop: null, hist: [], stable: 0,
           need: false, lastQ: null, gone: 0, shooting: false, torch: false, cropQ: null, dragging: -1, kind: '', meta: {}};

  // ------------------------------------------------------------------ OpenCV (loaded once, kept by the phone)
  var cvReady = null;
  function loadCV() {
    if (cvReady) return cvReady;
    cvReady = new Promise(function (res, rej) {
      if (window.cv && window.cv.Mat) { res(); return; }
      var s = document.createElement('script');
      s.src = CFG.cv; s.async = true;
      s.onload = function () {
        var c = window.cv;
        if (c && c.Mat) { res(); return; }
        if (c && typeof c.then === 'function') {            // newer builds: a promise of the module
          c.then(function (m) { if (m && m.Mat) window.cv = m; res(); });
          return;
        }
        if (c) { c.onRuntimeInitialized = function () { res(); }; } else rej(new Error('scanner'));
      };
      s.onerror = function () { cvReady = null; rej(new Error('The scanner didn\'t load - check the signal and try again.')); };
      document.head.appendChild(s);
    });
    return cvReady;
  }

  // ------------------------------------------------------------------ geometry
  function dist(a, b) { return Math.hypot(a.x - b.x, a.y - b.y); }
  function order(p) {       // -> [top-left, top-right, bottom-right, bottom-left]
    var s = p.slice().sort(function (a, b) { return (a.x + a.y) - (b.x + b.y); });
    var tl = s[0], br = s[3], rest = [s[1], s[2]];
    var tr = rest[0].x - rest[0].y > rest[1].x - rest[1].y ? rest[0] : rest[1];
    var bl = tr === rest[0] ? rest[1] : rest[0];
    return [tl, tr, br, bl];
  }
  function scaleQ(q, k) { return q.map(function (p) { return {x: p.x * k, y: p.y * k}; }); }
  function fullQ(w, h) { return [{x: 0, y: 0}, {x: w, y: 0}, {x: w, y: h}, {x: 0, y: h}]; }
  function polyArea(q) {
    var a = 0;
    for (var i = 0; i < 4; i++) { var j = (i + 1) % 4; a += q[i].x * q[j].y - q[j].x * q[i].y; }
    return Math.abs(a / 2);
  }

  // the page in a picture: the biggest 4-cornered shape (edges, then "bright paper on a darker background")
  function findQuad(src) {
    var cv = window.cv, w = src.cols, h = src.rows, minA = w * h * 0.12, best = null, bestA = 0;
    var gray = new cv.Mat(), blur = new cv.Mat(), edges = new cv.Mat(), th = new cv.Mat();
    var k = cv.Mat.ones(3, 3, cv.CV_8U), anchor = new cv.Point(-1, -1);
    try {
      cv.cvtColor(src, gray, src.channels() === 4 ? cv.COLOR_RGBA2GRAY : cv.COLOR_RGB2GRAY);
      cv.GaussianBlur(gray, blur, new cv.Size(5, 5), 0);
      cv.Canny(blur, edges, 30, 100);
      cv.dilate(edges, edges, k, anchor, 2);
      cv.threshold(blur, th, 0, 255, cv.THRESH_BINARY + cv.THRESH_OTSU);
      cv.morphologyEx(th, th, cv.MORPH_OPEN, k, anchor, 2);
      [edges, th].forEach(function (bin) {
        var cs = new cv.MatVector(), hi = new cv.Mat();
        cv.findContours(bin, cs, hi, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE);
        for (var i = 0; i < cs.size(); i++) {
          var c = cs.get(i), a = cv.contourArea(c);
          if (a > minA && a > bestA) {
            var peri = cv.arcLength(c, true), ap = new cv.Mat();
            for (var e = 0.015; e <= 0.08; e += 0.0125) {
              cv.approxPolyDP(c, ap, e * peri, true);
              if (ap.rows <= 4) break;
            }
            if (ap.rows === 4 && cv.isContourConvex(ap)) {
              var pts = [];
              for (var j = 0; j < 4; j++) pts.push({x: ap.data32S[j * 2], y: ap.data32S[j * 2 + 1]});
              var q = order(pts), aq = polyArea(q);
              if (aq > minA && aq < w * h * 0.995) { best = q; bestA = a; }
            }
            ap.delete();
          }
          c.delete();
        }
        cs.delete(); hi.delete();
      });
    } finally { gray.delete(); blur.delete(); edges.delete(); th.delete(); k.delete(); }
    return best;
  }

  // v5.2.2 the neural network's corners -> the exact page edge near each ML side: along each side, look across it for the step from the bright
  // paper (inside) to the background (outside); a straight line through those points (RANSAC); corners = where lines meet.
  function refineOnce(src, q) {
    var cv = window.cv, w = src.cols, h = src.rows, diag = Math.hypot(w, h), band = Math.max(8, Math.round(diag * 0.03));
    var gray = new cv.Mat();
    cv.cvtColor(src, gray, cv.COLOR_RGBA2GRAY);
    cv.GaussianBlur(gray, gray, new cv.Size(3, 3), 0);
    var G = gray.data, cx = 0, cy = 0;
    q.forEach(function (p) { cx += p.x / 4; cy += p.y / 4; });
    function px(x, y) { x = Math.round(x); y = Math.round(y); return x < 0 || y < 0 || x >= w || y >= h ? -1 : G[y * w + x]; }
    var W = 9, lines = [];
    function num(x, y) { return x - y; }
    for (var s = 0; s < 4; s++) {
      var a = q[s], b = q[(s + 1) % 4], dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy);
      var nx = -dy / len, ny = dx / len;
      if ((a.x - cx) * nx + (a.y - cy) * ny < 0) { nx = -nx; ny = -ny; }          // outward
      var pts = [];
      for (var t = 0.06; t <= 0.94; t += 0.02) {
        var bx = a.x + dx * t, by = a.y + dy * t, prof = [];
        for (var d = -band - W; d <= band + W; d++) prof.push(px(bx + nx * d, by + ny * d));
        var best = 0, bd = null, scores = [], ref = prof.slice(0, band).filter(function (v) { return v >= 0; }).sort(num);
        var paper = ref.length ? ref[ref.length >> 1] : 255;     // how bright the paper is just inside this spot
        for (var i = W; i < prof.length - W; i++) {
          var ins = [], outs = [], si = 0, so = 0, ok = true;
          for (var k = 1; k <= W; k++) { var u = prof[i - k], v = prof[i + k]; if (u < 0 || v < 0) { ok = false; break; } ins.push(u); outs.push(v); si += u; so += v; }
          if (!ok) continue;
          ins.sort(num); outs.sort(num);
          // the step must hold for the averages (sharp position) AND the medians (not just a thin printed line)
          var sc = Math.min((si - so) / W, ins[W >> 1] - outs[W >> 1]);
          if (ins[W >> 1] < paper - 30) sc = 0;          // the inside of a real edge is paper (not a stripe of the background)
          scores.push([i - W - band, sc]);
          if (sc > best) best = sc;
        }
        // the OUTERMOST clear step is the paper's edge (a bold heading inside the page can be a stronger step)
        var lim = 6;
        for (var j = scores.length - 1; j >= 0; j--) {
          if (scores[j][1] >= lim) {        // the local peak around it
            var pk = j; while (pk > 0 && scores[pk - 1][1] > scores[pk][1]) pk--;
            bd = scores[pk][0]; break;
          }
        }
        if (bd !== null) pts.push({x: bx + nx * bd, y: by + ny * bd});
      }
      // straight lines through the points (RANSAC); of the good ones, the OUTERMOST is the paper's edge
      var bestIn = null, bestOut = -1e9, need = Math.max(5, pts.length * 0.25);
      for (var it = 0; it < 80 && pts.length >= 4; it++) {
        var p1 = pts[(Math.random() * pts.length) | 0], p2 = pts[(Math.random() * pts.length) | 0];
        var ex = p2.x - p1.x, ey = p2.y - p1.y, el = Math.hypot(ex, ey);
        if (el < len * 0.2) continue;
        var mx = -ey / el, my = ex / el, c = p1.x * mx + p1.y * my, inl = [], o = 0;
        pts.forEach(function (p) { if (Math.abs(p.x * mx + p.y * my - c) < 2.5) inl.push(p); });
        if (inl.length < need) continue;
        inl.forEach(function (p) { o += (p.x - cx) * nx + (p.y - cy) * ny; });
        o /= inl.length;
        if (o > bestOut + 1.5 || (Math.abs(o - bestOut) <= 1.5 && inl.length > bestIn.length)) { bestOut = o; bestIn = inl; }
      }
      if (bestIn) {
        // least squares through the inliers (direction by PCA)
        var mxs = 0, mys = 0; bestIn.forEach(function (p) { mxs += p.x; mys += p.y; }); mxs /= bestIn.length; mys /= bestIn.length;
        var sxx = 0, syy = 0, sxy = 0; bestIn.forEach(function (p) { var ux = p.x - mxs, uy = p.y - mys; sxx += ux * ux; syy += uy * uy; sxy += ux * uy; });
        var th = 0.5 * Math.atan2(2 * sxy, sxx - syy), ldx = Math.cos(th), ldy = Math.sin(th);
        lines.push({nx: -ldy, ny: ldx, c: -ldy * mxs + ldx * mys, n: bestIn.length});
      } else lines.push(null);
    }
    gray.delete();
    function mlLine(s) { var a = q[s], b = q[(s + 1) % 4], dx = b.x - a.x, dy = b.y - a.y, l = Math.hypot(dx, dy); var nx = -dy / l, ny = dx / l; return {nx: nx, ny: ny, c: a.x * nx + a.y * ny}; }
    var L = lines.map(function (l, s) { return l || mlLine(s); }), found = lines.filter(Boolean).length, out = [];
    for (var k = 0; k < 4; k++) {
      var p = L[(k + 3) % 4], r = L[k], det = p.nx * r.ny - p.ny * r.nx;
      var c2 = Math.abs(det) < 1e-6 ? null : {x: (p.c * r.ny - p.ny * r.c) / det, y: (p.nx * r.c - p.c * r.nx) / det};
      out.push(c2 && Math.hypot(c2.x - q[k].x, c2.y - q[k].y) < diag * 0.06 ? c2 : q[k]);
    }
    return {q: out, sides: found, support: lines.reduce(function (t, l) { return t + (l ? l.n : 0); }, 0)};
  }

  // twice: the 2nd look starts from the 1st answer, so a side the network placed far off gets a 2nd chance
  function refineQuad(src, q) {
    var r1 = refineOnce(src, q), r2 = refineOnce(src, r1.q), r = r2.sides >= r1.sides ? r2 : r1;
    // a sanity check: still a convex 4-cornered shape about the size the network saw - else keep the network's corners
    var a0 = polyArea(q), a1 = polyArea(r.q);
    if (!convex(r.q) || a1 < a0 * 0.7 || a1 > a0 * 1.45) return {q: q, sides: 0, support: 0};
    return r;
  }
  function convex(q) {
    var sign = 0;
    for (var i = 0; i < 4; i++) {
      var a = q[i], b = q[(i + 1) % 4], c = q[(i + 2) % 4], z = (b.x - a.x) * (c.y - b.y) - (b.y - a.y) * (c.x - b.x);
      if (Math.abs(z) < 1e-9) return false;
      if (!sign) sign = Math.sign(z); else if (Math.sign(z) !== sign) return false;
    }
    return true;
  }
  function clampQ(q, w, h) { return q.map(function (p) { return {x: Math.max(0, Math.min(w, p.x)), y: Math.max(0, Math.min(h, p.y))}; }); }

  // v5.2.2 the page finder: a small neural network (DocCornerNet, ~2 MB, runs on the phone) says where the 4 corners
  // are - also on a light table, with clutter around, a thumb on a corner; then refineQuad() puts each side exactly on the
  // paper's edge. If the network can't load (old phone), the older edge finder (findQuad) is used.
  var CORNERS = ['topLeft', 'topRight', 'bottomRight', 'bottomLeft'], mlReady = null;
  function loadML() {
    if (mlReady) return mlReady;
    mlReady = import(CFG.ml + 'scanic-mlDetector.js').then(function (m) {
      return m.initializeMl({assetBaseUrl: CFG.ml, numThreads: 1}).then(function () { S.ml = true; return m; });
    }).catch(function () { S.ml = false; return null; });
    return mlReady;
  }
  // c: a canvas (<= 1000 px) -> Promise {q, sure} in c's pixels, or null = no page.
  // big (optional): the same picture larger - a 2nd look by the network (it sometimes sees a hard page better one way);
  // the answer whose sides line up best with real paper edges wins. sure = all 4 sides found along most of their length.
  function locate(c, big, orig) {
    return loadML().then(function (m) {
      if (!m) return classic(c);
      var looks = [{src: c, k: 1}];
      if (big && big.width > c.width * 1.2) looks.push({src: big, k: c.width / big.width});
      if (orig && orig !== big) { var od = dims(orig); looks.push({src: orig, k: c.width / od.w}); }   // the picture as it came
      var mat = window.cv.imread(c), best = null;
      return looks.reduce(function (pr, lk) {
        return pr.then(function () {
          return m.detectDocumentMl(lk.src, {assetBaseUrl: CFG.ml, numThreads: 1}).then(function (r) {
            if (!r || !r.corners || (r.score !== null && r.score < 0.5)) return;
            var q = CORNERS.map(function (n) { return {x: r.corners[n].x * lk.k, y: r.corners[n].y * lk.k}; });
            var rf = refineQuad(mat, q);
            if (!best || rf.support > best.support) best = rf;
          });
        });
      }, Promise.resolve()).then(function () {
        mat.delete();
        if (!best) return classic(c);
        return {q: clampQ(best.q, c.width, c.height), sure: best.sides === 4 && best.support >= 155};
      }, function () { mat.delete(); return classic(c); });
    });
  }
  function classic(c) {
    var m = window.cv.imread(c), q = null;
    try { q = findQuad(m); } catch (e) { q = null; } finally { m.delete(); }
    return q ? {q: q, sure: false} : null;
  }

  // ------------------------------------------------------------------ images
  function canvasOf(w, h) { var c = document.createElement('canvas'); c.width = w; c.height = h; return c; }
  function fit(w, h, max) { var k = Math.min(1, max / Math.max(w, h)); return {w: Math.round(w * k), h: Math.round(h * k), k: k}; }
  function toBlob(canvas, q) {
    return new Promise(function (res) { canvas.toBlob(function (b) { res(b); }, 'image/jpeg', q || JPEG_Q); });
  }
  function blobImage(blob) {
    if (window.createImageBitmap) {
      return createImageBitmap(blob, {imageOrientation: 'from-image'}).catch(function () { return createImageBitmap(blob); })
        .catch(function () { return imgEl(blob); });
    }
    return imgEl(blob);
  }
  function imgEl(blob) {
    return new Promise(function (res, rej) {
      var im = new Image(), u = URL.createObjectURL(blob);
      im.onload = function () { URL.revokeObjectURL(u); res(im); };
      im.onerror = function () { URL.revokeObjectURL(u); rej(new Error('picture')); };
      im.src = u;
    });
  }
  function dims(im) { return {w: im.naturalWidth || im.width, h: im.naturalHeight || im.height}; }

  // a page's look: straighten + crop (perspective), turn, clean
  var LUT = {};
  function table(bp, wp, g) {
    var key = bp + ',' + wp + ',' + g;
    if (LUT[key]) return LUT[key];
    var t = new Uint8Array(256);
    for (var v = 0; v < 256; v++) {
      var x = Math.min(1, Math.max(0, (v - bp) / (wp - bp)));
      t[v] = Math.round(Math.pow(x, g) * 255);
    }
    return (LUT[key] = t);
  }
  function applyTable(mat, t) {
    var d = mat.data, n = d.length, ch = mat.channels();
    for (var i = 0; i < n; i++) { if (ch === 4 && (i & 3) === 3) continue; d[i] = t[d[i]]; }
  }
  function flatten(cv, one) {   // one channel / its paper background (shadows, uneven light) -> white paper
    var small = new cv.Mat(), bg = new cv.Mat(), k = cv.Mat.ones(7, 7, cv.CV_8U);
    var sw = Math.max(32, Math.round(one.cols / 4)), sh = Math.max(32, Math.round(one.rows / 4));
    cv.resize(one, small, new cv.Size(sw, sh), 0, 0, cv.INTER_AREA);
    cv.dilate(small, small, k, new cv.Point(-1, -1), 1);
    cv.medianBlur(small, small, 15);
    cv.resize(small, bg, new cv.Size(one.cols, one.rows), 0, 0, cv.INTER_LINEAR);
    cv.divide(one, bg, one, 255);
    small.delete(); bg.delete(); k.delete();
  }
  function sharpen(cv, one, amount) {   // unsharp mask: crisper letters, no halos at this strength
    var b = new cv.Mat();
    cv.GaussianBlur(one, b, new cv.Size(0, 0), 1.2);
    cv.addWeighted(one, 1 + amount, b, -amount, 0, one);
    b.delete();
  }
  function render(p) {        // -> Promise: p.out (Blob), p.url, p.warn
    return blobImage(p.src).then(function (im) {
      var cv = window.cv, d = dims(im), c = canvasOf(d.w, d.h);
      c.getContext('2d').drawImage(im, 0, 0);
      if (im.close) im.close();
      var src = cv.imread(c), dst = new cv.Mat(), warn = [];
      c.width = c.height = 1;
      try {
        if (p.photo) {
          var f = fit(src.cols, src.rows, LONG);
          cv.resize(src, dst, new cv.Size(f.w, f.h), 0, 0, cv.INTER_AREA);
        } else {
          var q = p.quad, W = Math.max(dist(q[0], q[1]), dist(q[3], q[2])), H = Math.max(dist(q[0], q[3]), dist(q[1], q[2]));
          var k = Math.min(LONG / Math.max(W, H), 1.5);
          W = Math.max(50, Math.round(W * k)); H = Math.max(50, Math.round(H * k));
          var a = cv.matFromArray(4, 1, cv.CV_32FC2, [q[0].x, q[0].y, q[1].x, q[1].y, q[2].x, q[2].y, q[3].x, q[3].y]);
          var b = cv.matFromArray(4, 1, cv.CV_32FC2, [0, 0, W - 1, 0, W - 1, H - 1, 0, H - 1]);
          var M = cv.getPerspectiveTransform(a, b);
          cv.warpPerspective(src, dst, M, new cv.Size(W, H), k > 1 ? cv.INTER_CUBIC : cv.INTER_AREA, cv.BORDER_REPLICATE, new cv.Scalar());
          a.delete(); b.delete(); M.delete();
          // trim a hair inside the edges: no dark line of the table along the border
          var t = Math.round(Math.min(W, H) * 0.008);
          if (t > 0 && W > 4 * t && H > 4 * t) {
            var roi = dst.roi(new cv.Rect(t, t, W - 2 * t, H - 2 * t)), cut = roi.clone();
            roi.delete(); dst.delete(); dst = cut;
          }
        }
        if (p.rot) {
          var codes = [null, cv.ROTATE_90_CLOCKWISE, cv.ROTATE_180, cv.ROTATE_90_COUNTERCLOCKWISE];
          cv.rotate(dst, dst, codes[p.rot]);
        }
        // checks on the straightened page: blurry (little detail), dark
        var g = new cv.Mat(), gs = new cv.Mat(), lap = new cv.Mat(), mean = new cv.Mat(), sd = new cv.Mat();
        cv.cvtColor(dst, g, cv.COLOR_RGBA2GRAY);
        var f2 = fit(g.cols, g.rows, 1000);
        cv.resize(g, gs, new cv.Size(f2.w, f2.h), 0, 0, cv.INTER_AREA);
        cv.Laplacian(gs, lap, cv.CV_64F);
        cv.meanStdDev(lap, mean, sd);
        var sharp = sd.data64F[0] * sd.data64F[0];
        cv.meanStdDev(gs, mean, sd);
        var light = mean.data64F[0];
        lap.delete(); mean.delete(); sd.delete(); gs.delete();
        if (light < 70) warn.push('This page is very dark - turn on a light or move to a brighter spot.');
        else if (!p.photo && sharp < 35) warn.push('This page looks blurry - the text may be hard to read.');
        p.sharp = Math.round(sharp); p.light = Math.round(light);
        // the look
        if (!p.photo && (p.mode === 'clean' || p.mode === 'gray')) {
          flatten(cv, g);
          sharpen(cv, g, p.mode === 'clean' ? 0.8 : 0.5);
          applyTable(g, p.mode === 'clean' ? table(60, 225, 1.6) : table(25, 245, 1.0));
          cv.cvtColor(g, dst, cv.COLOR_GRAY2RGBA);
        } else if (!p.photo) {
          var ch = new cv.MatVector();
          cv.split(dst, ch);
          for (var i = 0; i < 3; i++) { var one = ch.get(i); flatten(cv, one); sharpen(cv, one, 0.35); ch.set(i, one); one.delete(); }
          cv.merge(ch, dst);
          ch.delete();
          applyTable(dst, table(15, 242, 1.05));
        }
        g.delete();
        var out = canvasOf(dst.cols, dst.rows);
        cv.imshow(out, dst);
        return toBlob(out, JPEG_Q).then(function (blob) {
          out.width = out.height = 1;
          if (p.url) URL.revokeObjectURL(p.url);
          p.out = blob; p.url = URL.createObjectURL(blob); p.warn = warn; p.dirty = false;
          return p;
        });
      } finally { src.delete(); dst.delete(); }
    });
  }

  // a new page from a picture (camera frame or photo): kept as a JPEG (memory), corners found on a smaller copy
  function addPage(canvasOrImage, quadHint) {
    var d = dims(canvasOrImage), f = fit(d.w, d.h, KEEP), c = canvasOf(f.w, f.h);
    c.getContext('2d').drawImage(canvasOrImage, 0, 0, f.w, f.h);
    var p = {photo: S.photo, mode: S.photo ? 'photo' : 'clean', rot: 0, quad: fullQ(f.w, f.h), found: false, sure: false, w: f.w, h: f.h};
    var find = Promise.resolve(null);
    if (!S.photo) {
      var sf = fit(f.w, f.h, 1000), sc = canvasOf(sf.w, sf.h);
      sc.getContext('2d').drawImage(c, 0, 0, sf.w, sf.h);
      find = locate(sc, c, canvasOrImage);
    }
    return find.then(function (got) {
      if (got) { p.quad = scaleQ(got.q, 1 / sf.k); p.found = true; p.sure = got.sure; }
      else if (quadHint) { p.quad = scaleQ(quadHint, f.k); p.found = true; }
      return toBlob(c, 0.95);
    }).then(function (blob) {
      c.width = c.height = 1;
      p.src = blob;
      S.pages.push(p);
      S.cur = S.pages.length - 1;
      return render(p);
    }).then(function () { thumbs(); return p; });
  }

  // ------------------------------------------------------------------ steps
  function step(name) {
    $$('[data-step]').forEach(function (el) { el.hidden = el.getAttribute('data-step') !== name; });
    document.body.classList.toggle('scn-dark', name === 'camera' || name === 'crop');
    if (name !== 'camera') stopCamera();
    window.scrollTo(0, 0);
  }
  function busy(text) {
    var b = $('[data-busy]');
    b.hidden = !text;
    if (text) $('[data-busy-text]').textContent = text;
  }
  function msg(sel, text) { var m = $(sel); if (!m) return; m.textContent = text || ''; m.hidden = !text; }

  // ------------------------------------------------------------------ camera
  function startCamera() {
    msg('[data-msg]', '');
    if (!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia)) {
      msg('[data-msg]', 'This browser can\'t open the camera here. Use Pick from photos, or open the app from the home screen.');
      return Promise.resolve(false);
    }
    busy('Opening the camera…');
    return loadCV().then(function () {
      // the biggest picture the camera gives (4:3 like a photo; the phone picks the closest it has)
      return navigator.mediaDevices.getUserMedia({audio: false, video: {facingMode: {ideal: 'environment'},
        width: {ideal: 4096}, height: {ideal: 3072}, aspectRatio: {ideal: 4 / 3}}});
    }).then(function (stream) {
      S.stream = stream;
      S.track = stream.getVideoTracks()[0];
      S.still = null;
      try { if (window.ImageCapture) S.still = new ImageCapture(S.track); } catch (e) { S.still = null; }   // Android: real photos
      var st = S.track.getSettings ? S.track.getSettings() : {};
      if (st.width && st.height && st.width * st.height < 3e6 && S.track.applyConstraints) {      // small? try 4K
        return S.track.applyConstraints({width: {ideal: 3840}, height: {ideal: 2160}}).catch(function () {}).then(function () { return stream; });
      }
      return stream;
    }).then(function (stream) {
      var v = $('video', $('[data-step="camera"]'));
      v.srcObject = stream;
      step('camera');
      var caps = S.track.getCapabilities ? S.track.getCapabilities() : {};
      $('[data-act="torch"]').hidden = !caps.torch;
      return v.play().catch(function () {}).then(function () {
        busy('');
        showRes(v);
        S.hist = []; S.stable = 0; S.need = false; S.gone = 0;
        hint('Point at the page');
        thumbs();
        S.loop = setInterval(tick, 150);
        return true;
      });
    }).catch(function (e) {
      busy('');
      stopCamera();
      step(S.pages.length ? 'review' : 'start');
      var name = e && e.name;
      msg(S.pages.length ? '[data-send-msg]' : '[data-msg]', name === 'NotAllowedError' ?
        'The camera is blocked for this app. Allow it (iPhone: Settings → Safari → Camera → Allow), or use Pick from photos.' :
        (e && e.message && name !== 'NotFoundError' ? e.message : 'The camera couldn\'t be opened. Use Pick from photos.'));
      return false;
    });
  }
  function stopCamera() {
    if (S.loop) { clearInterval(S.loop); S.loop = null; }
    if (S.stream) { S.stream.getTracks().forEach(function (t) { t.stop(); }); S.stream = null; S.track = null; }
    S.torch = false;
    var tb = $('[data-act="torch"]'); if (tb) { tb.classList.remove('on'); tb.setAttribute('aria-pressed', 'false'); }
  }
  function showRes(v) {            // the camera's size, small in the corner ("Camera 3024×4032 · photo")
    var r = $('[data-res]');
    if (!r) return;
    var w = v.videoWidth, h = v.videoHeight;
    r.textContent = w ? 'Camera ' + w + '×' + h + (S.still ? ' · photo' : '') : '';
    S.camRes = w ? w + 'x' + h + (S.still ? '+photo' : '') : '';
  }
  function hint(t, ok) { var h = $('[data-hint]'); h.textContent = t; h.classList.toggle('ok', !!ok); }

  var small = null;
  function tick() {
    var v = $('video', $('[data-step="camera"]'));
    if (!v.videoWidth || S.shooting || S.ticking) return;
    var f = fit(v.videoWidth, v.videoHeight, DETECT);
    if (!small) small = canvasOf(f.w, f.h);
    if (small.width !== f.w || small.height !== f.h) { small.width = f.w; small.height = f.h; }
    small.getContext('2d').drawImage(v, 0, 0, f.w, f.h);
    if (S.photo) { drawQuad(null, v); hint('Tap the button to take the photo'); return; }
    S.ticking = true;
    locate(small).then(function (got) {
      S.ticking = false;
      if (!S.stream || S.shooting) return;
      after(got ? got.q.map(function (p) { return {x: p.x / f.w, y: p.y / f.h}; }) : null, v);
    }, function () { S.ticking = false; });
  }
  function after(nq, v) {
    // the outline moves smoothly (half way to the new place each time), Auto looks at the raw positions
    S.shown = nq ? (S.shown ? nq.map(function (p, i) { return {x: (p.x + S.shown[i].x) / 2, y: (p.y + S.shown[i].y) / 2}; }) : nq) : null;
    drawQuad(S.shown, v);
    if (!nq) {
      S.hist = []; S.stable = 0; S.gone++;
      if (S.gone >= 3) S.need = false;
      setRing(0);
      hint(S.pages.length ? 'Next page - or tap Done' : 'Point at the page');
      return;
    }
    S.gone = 0;
    if (S.need) {
      if (!S.lastQ || move(nq, S.lastQ) > 0.12) S.need = false;
      else { hint('Next page - or tap Done'); setRing(0); return; }
    }
    var prev = S.hist[S.hist.length - 1];
    S.hist.push(nq);
    if (S.hist.length > 8) S.hist.shift();
    S.stable = prev && move(nq, prev) < 0.018 ? S.stable + 1 : 0;
    if (!S.auto) { hint('Tap the button'); setRing(0); return; }
    setRing(Math.min(1, S.stable / 5));
    if (S.stable >= 5) { hint('Taking it ✓', true); shoot(nq); }
    else hint('Hold still…');
  }
  function move(a, b) { var m = 0; for (var i = 0; i < 4; i++) m = Math.max(m, Math.hypot(a[i].x - b[i].x, a[i].y - b[i].y)); return m; }
  function setRing(x) { $('.scn-shutter').style.setProperty('--ring', Math.round(x * 360) + 'deg'); }

  function drawQuad(nq, v) {            // the green outline, over the picture as shown (object-fit: cover)
    var svg = $('.scn-quad'), poly = $('polygon', svg), W = v.clientWidth, H = v.clientHeight;
    svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
    if (!nq) { poly.setAttribute('points', ''); return; }
    var k = Math.max(W / v.videoWidth, H / v.videoHeight), ox = (W - v.videoWidth * k) / 2, oy = (H - v.videoHeight * k) / 2;
    poly.setAttribute('points', nq.map(function (p) {
      return (p.x * v.videoWidth * k + ox).toFixed(1) + ',' + (p.y * v.videoHeight * k + oy).toFixed(1);
    }).join(' '));
  }

  function shoot(nq) {
    var v = $('video', $('[data-step="camera"]'));
    if (S.shooting || !v.videoWidth) return;
    S.shooting = true;
    var fl = $('.scn-flash'); fl.classList.remove('go'); void fl.offsetWidth; fl.classList.add('go');
    if (navigator.vibrate) navigator.vibrate(25);
    var vw = v.videoWidth, vh = v.videoHeight;
    var frame = function () { var c = canvasOf(vw, vh); c.getContext('2d').drawImage(v, 0, 0); return c; };
    S.lastQ = nq; S.need = true; S.hist = []; S.stable = 0; setRing(0);
    // Android: a real photo (full camera resolution, its own focus); iPhone / if that fails: the camera picture now
    var got = S.still ? S.still.takePhoto().then(blobImage).catch(function () { return frame(); }) : Promise.resolve(frame());
    got.then(function (pic) {
      var d = dims(pic), same = Math.abs(d.w / d.h - vw / vh) < 0.02;
      var hintQ = nq && same ? nq.map(function (p) { return {x: p.x * d.w, y: p.y * d.h}; }) : null;
      return addPage(pic, hintQ).then(function () { if (pic.close) pic.close(); else { pic.width = pic.height = 1; } });
    }).then(function () {
      S.shooting = false;
      hint(S.photo ? 'Another photo - or tap Done' : 'Next page - or tap Done', true);
    }).catch(function () { S.shooting = false; hint('That didn\'t work - try again'); });
  }

  function thumbs() {
    var n = S.pages.length, last = S.pages[n - 1];
    var t = $('.scn-thumbs');
    $('.scn-count', t).textContent = n;
    t.classList.toggle('has', n > 0);
    if (last && last.url) $('img', t).src = last.url;
    $('.scn-done').disabled = !n;
  }

  // ------------------------------------------------------------------ pick from photos
  function pickPhotos() { var f = $('[data-file]'); f.removeAttribute('capture'); f.value = ''; f.click(); }
  function phoneCamera() {          // v5.2.1: the phone's own camera app - a full photo (iPhone 12 MP, its focus + HDR)
    var f = $('[data-file]'); f.setAttribute('capture', 'environment'); f.value = ''; S.native = true; f.click();
  }
  $('[data-file]').addEventListener('change', function () {
    var files = Array.prototype.slice.call(this.files || []), first = S.pages.length;
    if (!files.length) return;
    stopCamera();
    busy('Reading the pictures…');
    loadCV().then(function () {
      return files.reduce(function (p, file, i) {
        return p.then(function () {
          busy('Straightening page ' + (S.pages.length + 1) + '…');
          return blobImage(file).then(function (im) { return addPage(im).then(function () { if (im.close) im.close(); }); })
            .catch(function () { msg('[data-send-msg]', 'One of the pictures couldn\'t be read.'); });
        });
      }, Promise.resolve());
    }).then(function () {
      busy('');
      if (!S.pages.length) { step('start'); return; }
      // v5.2.3 a page whose corners the scanner isn't sure about: straight to "Check the corners"
      var unsure = -1;
      for (var i = first; i < S.pages.length; i++) { if (!S.pages[i].photo && !S.pages[i].sure) { unsure = i; break; } }
      if (unsure >= 0) { S.cur = unsure; S.autoCrop = true; showCrop(); }
      else { S.cur = S.pages.length - 1; showReview(); }
    }, function (e) { busy(''); msg('[data-msg]', e.message); step('start'); });
  });

  // ------------------------------------------------------------------ check the pages
  function showReview() {
    if (!S.pages.length) { step('start'); return; }
    step('review');
    S.cur = Math.max(0, Math.min(S.cur, S.pages.length - 1));
    var p = S.pages[S.cur];
    var go = p.dirty ? (busy('Cleaning the page…'), render(p)) : Promise.resolve(p);
    go.then(function () {
      busy('');
      $('[data-big]').src = p.url;
      $('[data-page-title]').textContent = 'Page ' + (S.cur + 1) + ' of ' + S.pages.length;
      var w = $('[data-warn]');
      w.hidden = !(p.warn && p.warn.length);
      w.innerHTML = '';
      if (p.warn && p.warn.length) {
        w.textContent = p.warn.join(' ') + ' ';
        var r = document.createElement('button'); r.type = 'button'; r.textContent = 'Retake'; r.setAttribute('data-act', 'retake');
        w.appendChild(r);
      }
      if (!p.photo && !p.sure) {
        w.hidden = false;
        w.appendChild(document.createTextNode(p.found ? ' Check the corners of the page. ' : ' The page edges weren\'t found - set the corners. '));
        var cb = document.createElement('button'); cb.type = 'button'; cb.textContent = 'Check corners'; cb.setAttribute('data-act', 'crop');
        w.appendChild(cb);
      }
      $$('[data-mode]').forEach(function (b) {
        var on = b.getAttribute('data-mode') === p.mode;
        b.classList.toggle('on', on); b.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      $('[data-modes]').hidden = p.photo;
      $('[data-paper-only]').hidden = p.photo;
      strip();
      var n = S.pages.length, word = S.photo ? (n === 1 ? 'photo' : 'photos') : (n === 1 ? 'page' : 'pages');
      $('[data-act="send"]').textContent = (CFG.what === 'bol' ? 'Send BOL' : 'Send') + ' · ' + n + ' ' + word;
      $('[data-for-text]').textContent = forText();
    }, function () { busy(''); msg('[data-send-msg]', 'That page couldn\'t be cleaned - retake it.'); });
  }
  function strip() {
    var box = $('[data-strip]');
    box.innerHTML = '';
    S.pages.forEach(function (p, i) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'scn-tn' + (i === S.cur ? ' sel' : '');
      b.setAttribute('aria-label', 'Page ' + (i + 1));
      b.innerHTML = '<img alt=""><span>' + (i + 1) + '</span>';
      $('img', b).src = p.url || '';
      b.addEventListener('click', function () { S.cur = i; showReview(); });
      box.appendChild(b);
    });
    var add = document.createElement('button');
    add.type = 'button'; add.className = 'scn-tn add'; add.textContent = '＋'; add.setAttribute('aria-label', 'Add a page');
    add.addEventListener('click', addMore);
    box.appendChild(add);
    $('[data-move]').hidden = S.pages.length < 2;
  }
  function forText() {
    if (CFG.what === 'bol') return CFG.forText || '';
    return S.meta.text || '';
  }
  function addMore() { if (S.native) phoneCamera(); else startCamera(); }

  // ------------------------------------------------------------------ crop
  function showCrop() {
    var p = S.pages[S.cur];
    step('crop');
    $('[data-crop-title]').textContent = S.autoCrop ? 'Check the corners' : 'Crop';
    var img = $('[data-cropimg]'), u = URL.createObjectURL(p.src);
    S.cropQ = p.quad.map(function (q) { return {x: q.x, y: q.y}; });
    img.onload = function () { URL.revokeObjectURL(u); layoutCrop(); };
    img.src = u;
    $('[data-mag]').style.backgroundImage = 'none';
    blobUrl(p).then(function (bu) { $('[data-mag]').style.backgroundImage = 'url("' + bu + '")'; });
  }
  function blobUrl(p) { if (!p.srcUrl) p.srcUrl = URL.createObjectURL(p.src); return Promise.resolve(p.srcUrl); }
  function cropScale() {
    var img = $('[data-cropimg]'), p = S.pages[S.cur];
    return {k: img.clientWidth / p.w, ox: img.offsetLeft, oy: img.offsetTop};
  }
  function layoutCrop() {
    var s = cropScale(), box = $('[data-cropbox]');
    var pts = S.cropQ.map(function (q) { return {x: q.x * s.k + s.ox, y: q.y * s.k + s.oy}; });
    $('.scn-cropq').setAttribute('viewBox', '0 0 ' + box.clientWidth + ' ' + box.clientHeight);
    $('.scn-cropq polygon').setAttribute('points', pts.map(function (p) { return p.x.toFixed(1) + ',' + p.y.toFixed(1); }).join(' '));
    $$('[data-h]').forEach(function (h) {
      var p = pts[+h.getAttribute('data-h')];
      h.style.left = p.x + 'px'; h.style.top = p.y + 'px';
    });
  }
  function cropMove(e) {
    if (S.dragging < 0) return;
    e.preventDefault();
    var s = cropScale(), box = $('[data-cropbox]').getBoundingClientRect(), p = S.pages[S.cur];
    var x = (e.clientX - box.left - s.ox) / s.k, y = (e.clientY - box.top - s.oy) / s.k;
    x = Math.max(0, Math.min(p.w, x)); y = Math.max(0, Math.min(p.h, y));
    S.cropQ[S.dragging] = {x: x, y: y};
    layoutCrop();
    var mag = $('[data-mag]'), Z = 2.2, R = 55;
    mag.hidden = false;
    mag.style.backgroundSize = (p.w * s.k * Z) + 'px ' + (p.h * s.k * Z) + 'px';
    mag.style.backgroundPosition = (R - x * s.k * Z) + 'px ' + (R - y * s.k * Z) + 'px';
    var left = (e.clientX - box.left) < box.width / 2;      // keep it away from the finger
    mag.style.left = left ? 'auto' : '12px'; mag.style.right = left ? '12px' : 'auto';
  }
  root.addEventListener('pointerdown', function (e) {
    var h = e.target.closest && e.target.closest('[data-h]');
    if (!h) return;
    S.dragging = +h.getAttribute('data-h');
    h.setPointerCapture && h.setPointerCapture(e.pointerId);
    e.preventDefault();
  });
  root.addEventListener('pointermove', cropMove);
  root.addEventListener('pointerup', function () { if (S.dragging >= 0) { S.dragging = -1; $('[data-mag]').hidden = true; } });
  root.addEventListener('pointercancel', function () { S.dragging = -1; $('[data-mag]').hidden = true; });
  window.addEventListener('resize', function () { if (!$('[data-step="crop"]').hidden) layoutCrop(); });

  // ------------------------------------------------------------------ send
  function ref() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, '');
    var a = new Uint8Array(16); (window.crypto || {getRandomValues: function (x) { for (var i = 0; i < x.length; i++) x[i] = Math.random() * 256; return x; }}).getRandomValues(a);
    return Array.prototype.map.call(a, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
  }
  function send() {
    if (!S.pages.length) return;
    msg('[data-send-msg]', '');
    busy('Getting the pages ready…');
    var todo = S.pages.filter(function (p) { return p.dirty || !p.out; });
    todo.reduce(function (pr, p) { return pr.then(function () { return render(p); }); }, Promise.resolve()).then(function () {
      var item = {ref: ref(), url: CFG.post, at: Date.now(), label: (CFG.what === 'bol' ? 'BOL' : (S.meta.name || 'Document')) + ' · ' + CFG.bill,
                  fields: {ref: '', stop: CFG.what === 'bol' ? CFG.stop : S.meta.stop},
                  files: S.pages.map(function (p, i) { return {name: 'p' + ('0' + (i + 1)).slice(-2) + '.jpg', blob: p.out}; })};
      item.fields.ref = item.ref;
      item.fields.cam = ((S.native ? 'phone-camera' : (S.camRes || 'photos')) + (S.ml ? '+ml' : '')).slice(0, 40);
      if (CFG.what === 'doc') { item.fields.kind = S.meta.kind; item.fields.title = S.meta.title || ''; item.fields.amount = S.meta.amount || ''; }
      busy('Sending…');
      return window.FTOutbox.post(item).then(function (res) {
        if (res.ok) { done('sent=' + CFG.what); return; }
        if (res.drop) { busy(''); msg('[data-send-msg]', res.drop); return; }
        // no signal / signed out / server busy: keep it on the phone, it goes by itself later
        return window.FTOutbox.put(item).then(function () {
          S.sent = true; busy(''); step('queued');
          if (navigator.onLine) setTimeout(function () { window.FTOutbox.flush(); }, 4000);
        },
          function () { busy(''); msg('[data-send-msg]', 'No signal, and the phone couldn\'t keep it. Try again in a moment.'); });
      });
    }).catch(function () { busy(''); msg('[data-send-msg]', 'Something went wrong getting the pages ready - try again.'); });
  }
  function done(q) {
    S.sent = true;
    S.pages.forEach(function (p) { if (p.url) URL.revokeObjectURL(p.url); if (p.srcUrl) URL.revokeObjectURL(p.srcUrl); });
    location.replace(CFG.back + (CFG.back.indexOf('?') >= 0 ? '&' : '?') + q);
  }

  // ------------------------------------------------------------------ buttons
  root.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-act], [data-start], [data-mode]');
    if (!b) return;
    if (b.hasAttribute('data-start')) { begin(b.getAttribute('data-start')); return; }
    if (b.hasAttribute('data-mode')) {
      var p = S.pages[S.cur];
      if (p && p.mode !== b.getAttribute('data-mode')) { p.mode = b.getAttribute('data-mode'); p.dirty = true; showReview(); }
      return;
    }
    var a = b.getAttribute('data-act'), cur = S.pages[S.cur];
    switch (a) {
      case 'close': stopCamera(); if (S.pages.length) showReview(); else step('start'); break;
      case 'auto':
        S.auto = !S.auto; b.classList.toggle('on', S.auto); b.setAttribute('aria-pressed', S.auto ? 'true' : 'false');
        b.textContent = S.auto ? 'Auto' : 'Manual'; break;
      case 'torch':
        if (!S.track) break;
        S.torch = !S.torch;
        S.track.applyConstraints({advanced: [{torch: S.torch}]}).catch(function () {});
        b.classList.toggle('on', S.torch); b.setAttribute('aria-pressed', S.torch ? 'true' : 'false'); break;
      case 'photos': pickPhotos(); break;
      case 'native': stopCamera(); phoneCamera(); break;
      case 'shoot': shoot(S.hist[S.hist.length - 1] || null); break;
      case 'review': if (S.pages.length) { stopCamera(); S.cur = S.pages.length - 1; showReview(); } break;
      case 'discard':
        if (!S.pages.length || window.confirm('Throw away ' + (S.pages.length === 1 ? 'this page' : 'these ' + S.pages.length + ' pages') + '?')) {
          S.sent = true; location.replace(CFG.back);
        }
        break;
      case 'retake':
        if (cur) { S.pages.splice(S.cur, 1); S.cur = Math.min(S.cur, S.pages.length); }
        startCamera(); break;
      case 'delete':
        if (cur) { S.pages.splice(S.cur, 1); S.cur = Math.max(0, S.cur - 1); }
        if (S.pages.length) showReview(); else step('start');
        break;
      case 'rotate': if (cur) { cur.rot = (cur.rot + 1) % 4; cur.dirty = true; showReview(); } break;
      case 'add': addMore(); break;
      case 'left': case 'right':
        var j = S.cur + (a === 'left' ? -1 : 1);
        if (cur && j >= 0 && j < S.pages.length) { S.pages.splice(S.cur, 1); S.pages.splice(j, 0, cur); S.cur = j; showReview(); }
        break;
      case 'crop': if (cur && !cur.photo) showCrop(); break;
      case 'crop-cancel': S.autoCrop = false; showReview(); break;
      case 'crop-done':
        S.autoCrop = false;
        if (cur) { cur.quad = order(S.cropQ); cur.found = true; cur.sure = true; cur.dirty = true; }
        showReview(); break;
      case 'send': send(); break;
    }
  });

  // ------------------------------------------------------------------ start (BOL) / setup (document)
  function readMeta() {
    if (CFG.what !== 'doc') return true;
    var k = $('input[name="kind"]:checked'), st = $('input[name="stop"]:checked');
    if (!k) { msg('[data-msg]', 'Pick what kind of document it is.'); return false; }
    var stLabel = st ? st.parentNode.textContent.trim() : 'Whole load';
    S.meta = {kind: k.value, name: k.parentNode.textContent.trim().replace(/^\S+\s/, ''), stop: st ? st.value : '',
              title: ($('input[name="title"]') || {}).value || '', amount: ($('input[name="amount"]') || {}).value || ''};
    if (k.value === 'other' && S.meta.title.trim()) S.meta.name = S.meta.title.trim();
    S.meta.text = S.meta.name + ' · ' + stLabel + (S.meta.amount ? ' · $' + S.meta.amount.replace(/^\$\s*/, '') : '');
    S.photo = k.getAttribute('data-photo') === '1';
    return true;
  }
  function begin(how) {
    if (!readMeta()) return;
    if (how === 'photos') pickPhotos(); else if (how === 'native') phoneCamera(); else { S.native = false; startCamera(); }
  }
  // v5.2.3 iPhone: the main button opens the iPhone's own camera (a full 12 MP photo - Safari gives websites only
  // video from the live camera); the live camera with the outline + Auto is the 2nd choice. Android: the live camera
  // already takes real photos, so it stays the main button.
  function labels() {
    var k = $('input[name="kind"]:checked'), photoKind = !!(k && k.getAttribute('data-photo') === '1');
    var word = CFG.what === 'bol' ? 'Scan BOL' : (photoKind ? 'Take photos' : 'Scan');
    var cam = $('[data-start-label]'), nat = $('[data-native-label]');
    if (IOS) {
      if (nat) nat.textContent = word;
      if (cam) cam.textContent = photoKind ? 'Live camera' : 'Live scan (outline + Auto)';
    } else {
      if (cam) cam.textContent = word;
      if (nat) nat.textContent = 'Phone camera (sharpest)';
    }
  }
  function setupKind() {
    var k = $('input[name="kind"]:checked');
    if (!k) return;
    var am = $('[data-for-amount]'), ot = $('[data-for-other]');
    if (am) am.hidden = k.getAttribute('data-amount') !== '1';
    if (ot) ot.hidden = k.value !== 'other';
    labels();
  }
  root.addEventListener('change', function (e) { if (e.target.name === 'kind') setupKind(); });
  setupKind();
  CFG.forText = ($('.scn-for') || {}).textContent || '';
  $$('[data-native-btn]').forEach(function (el) { el.hidden = !!window.ImageCapture && !IOS; });   // Android shoots real photos already
  if (IOS) {                         // the iPhone camera button first and big, the live camera under it
    var nb = $('[data-start="native"]'), cb = $('[data-start="camera"]');
    if (nb && cb) { cb.parentNode.insertBefore(nb, cb); nb.classList.add('dapp-primary'); cb.classList.remove('dapp-primary'); }
    var chip = $('[data-act="native"]'); if (chip) chip.textContent = '12 MP';
  }
  labels();

  window.addEventListener('beforeunload', function (e) {
    if (S.pages.length && !S.sent) { e.preventDefault(); e.returnValue = ''; }
  });
  window.addEventListener('pagehide', stopCamera);

  // get the scanner ready in the background (the phone keeps it after the first time)
  var ld = $('[data-loading]');
  loadCV().then(function () { return loadML(); }).then(function () { if (ld) ld.hidden = true; root.setAttribute('data-ready', '1'); },
                function (e) { if (ld) ld.textContent = e.message; });
  // a BOL opens the camera right away (the button stays there if the phone wants a tap first)
  if (CFG.what === 'bol' && !IOS) startCamera();     // iPhone: the camera app needs a tap on "Scan BOL" first
  window.FTScan = {S: S, render: render, findQuad: findQuad, locate: locate, refineQuad: refineQuad};     // for tests
})();
