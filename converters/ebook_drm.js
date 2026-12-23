/* ebook_drm.js — HTML 电子书浏览器端解密（零依赖，纯 JS）
 *
 * 为什么不用 WebCrypto：
 *   file:// 下 window.isSecureContext === false，crypto.subtle 为 undefined。
 *   客户双击打开本地 HTML 时 WebCrypto 是关的，必须自带实现。
 *
 * 与 Python 端 ebook_drm.py 逐字节互通（RFC 8439 向量双向验证过）。
 *
 * 用法：
 *   EbookDRM.mount({pkg: __ENC__, unlockCode: '买家解锁码',
 *                   onReady: data => { ... }})
 *   data 与生成时的 DATA 完全一致，后续所有阅读功能不用改。
 *
 * v2 安全口径（与 ebook_drm.py 逐字节一致）：
 *   包里的 salt/iter/buyer/order/fp 只是公开派生参数；真正的秘密
 *   输入是解锁码，它混入 PBKDF2 且不写入 HTML。密文带 HMAC-SHA256
 *   （Encrypt-then-MAC），无码/错码/篡改一律在验 MAC 处抛错，
 *   绝不返回部分明文。v1 旧包（无 MAC、无码可解）直接拒绝：
 *   不兼容，旧包必须重新打包（已发出的旧 HTML 内嵌旧 JS 仍能
 *   打开，无法追溯修复）。
 */
(function (global) {
  'use strict';

  // ---------------------------------------------------------- ChaCha20
  function rotl(v, c) { return ((v << c) | (v >>> (32 - c))) >>> 0; }

  function block(key, ctr, nonce) {
    var s = new Uint32Array(16);
    s[0] = 0x61707865; s[1] = 0x3320646e;
    s[2] = 0x79622d32; s[3] = 0x6b206574;
    for (var i = 0; i < 8; i++) {
      s[4 + i] = (key[i * 4] | (key[i * 4 + 1] << 8) |
                  (key[i * 4 + 2] << 16) | (key[i * 4 + 3] << 24)) >>> 0;
    }
    s[12] = ctr >>> 0;
    s[13] = (nonce[0] | (nonce[1] << 8) | (nonce[2] << 16) | (nonce[3] << 24)) >>> 0;
    s[14] = (nonce[4] | (nonce[5] << 8) | (nonce[6] << 16) | (nonce[7] << 24)) >>> 0;
    s[15] = (nonce[8] | (nonce[9] << 8) | (nonce[10] << 16) | (nonce[11] << 24)) >>> 0;
    var w = new Uint32Array(s);

    function qr(a, b, c, d) {
      w[a] = (w[a] + w[b]) >>> 0; w[d] = rotl(w[d] ^ w[a], 16);
      w[c] = (w[c] + w[d]) >>> 0; w[b] = rotl(w[b] ^ w[c], 12);
      w[a] = (w[a] + w[b]) >>> 0; w[d] = rotl(w[d] ^ w[a], 8);
      w[c] = (w[c] + w[d]) >>> 0; w[b] = rotl(w[b] ^ w[c], 7);
    }
    for (var r = 0; r < 10; r++) {
      qr(0, 4, 8, 12); qr(1, 5, 9, 13); qr(2, 6, 10, 14); qr(3, 7, 11, 15);
      qr(0, 5, 10, 15); qr(1, 6, 11, 12); qr(2, 7, 8, 13); qr(3, 4, 9, 14);
    }
    var out = new Uint8Array(64);
    for (var j = 0; j < 16; j++) {
      var v = (w[j] + s[j]) >>> 0;
      out[j * 4] = v & 255; out[j * 4 + 1] = (v >>> 8) & 255;
      out[j * 4 + 2] = (v >>> 16) & 255; out[j * 4 + 3] = (v >>> 24) & 255;
    }
    return out;
  }

  function chacha20(key, nonce, data, counter) {
    counter = counter || 0;
    var res = new Uint8Array(data.length);
    for (var off = 0; off < data.length; off += 64) {
      var ks = block(key, counter + (off / 64), nonce);
      var n = Math.min(64, data.length - off);
      for (var i = 0; i < n; i++) res[off + i] = data[off + i] ^ ks[i];
    }
    return res;
  }

  // ---------------------------------------------------------- SHA-256
  var K = new Uint32Array([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
  ]);

  function sha256bytes(bytes) {
    var H = new Uint32Array([0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,
                             0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19]);
    var l = bytes.length;
    var withPad = new Uint8Array(((l + 9 + 63) >> 6) << 6);
    withPad.set(bytes);
    withPad[l] = 0x80;
    var bitLenHi = Math.floor(l * 8 / 0x100000000);
    var bitLenLo = (l * 8) >>> 0;
    var end = withPad.length;
    withPad[end - 8] = (bitLenHi >>> 24) & 255; withPad[end - 7] = (bitLenHi >>> 16) & 255;
    withPad[end - 6] = (bitLenHi >>> 8) & 255;  withPad[end - 5] = bitLenHi & 255;
    withPad[end - 4] = (bitLenLo >>> 24) & 255; withPad[end - 3] = (bitLenLo >>> 16) & 255;
    withPad[end - 2] = (bitLenLo >>> 8) & 255;  withPad[end - 1] = bitLenLo & 255;

    var w = new Uint32Array(64);
    for (var off = 0; off < end; off += 64) {
      for (var i = 0; i < 16; i++) {
        var p = off + i * 4;
        w[i] = ((withPad[p] << 24) | (withPad[p+1] << 16) |
                (withPad[p+2] << 8) | withPad[p+3]) >>> 0;
      }
      for (var i2 = 16; i2 < 64; i2++) {
        var x = w[i2-15], y = w[i2-2];
        var s0 = (rotl(x,25) ^ rotl(x,14) ^ (x >>> 3)) >>> 0;
        var s1 = (rotl(y,15) ^ rotl(y,13) ^ (y >>> 10)) >>> 0;
        w[i2] = (w[i2-16] + s0 + w[i2-7] + s1) >>> 0;
      }
      var a=H[0],b=H[1],c=H[2],d=H[3],e=H[4],f=H[5],g=H[6],h=H[7];
      for (var i3 = 0; i3 < 64; i3++) {
        var S1 = (rotl(e,26) ^ rotl(e,21) ^ rotl(e,7)) >>> 0;
        var ch = ((e & f) ^ (~e & g)) >>> 0;
        var t1 = (h + S1 + ch + K[i3] + w[i3]) >>> 0;
        var S0 = (rotl(a,30) ^ rotl(a,19) ^ rotl(a,10)) >>> 0;
        var mj = ((a & b) ^ (a & c) ^ (b & c)) >>> 0;
        var t2 = (S0 + mj) >>> 0;
        h=g; g=f; f=e; e=(d+t1)>>>0; d=c; c=b; b=a; a=(t1+t2)>>>0;
      }
      H[0]=(H[0]+a)>>>0; H[1]=(H[1]+b)>>>0; H[2]=(H[2]+c)>>>0; H[3]=(H[3]+d)>>>0;
      H[4]=(H[4]+e)>>>0; H[5]=(H[5]+f)>>>0; H[6]=(H[6]+g)>>>0; H[7]=(H[7]+h)>>>0;
    }
    var out = new Uint8Array(32);
    for (var k = 0; k < 8; k++) {
      out[k*4]=(H[k]>>>24)&255; out[k*4+1]=(H[k]>>>16)&255;
      out[k*4+2]=(H[k]>>>8)&255;  out[k*4+3]=H[k]&255;
    }
    return out;
  }

  function toHex(u8) {
    var s = '';
    for (var i = 0; i < u8.length; i++) s += ('0' + u8[i].toString(16)).slice(-2);
    return s;
  }

  // ---------------------------------------------------------- HMAC-SHA256
  function hmacSha256(keyBytes, msgBytes) {
    var B = 64;
    if (keyBytes.length > B) keyBytes = sha256bytes(keyBytes);
    var pad = new Uint8Array(B);
    pad.set(keyBytes);
    var ipad = new Uint8Array(B), opad = new Uint8Array(B);
    for (var i = 0; i < B; i++) {
      ipad[i] = pad[i] ^ 0x36;
      opad[i] = pad[i] ^ 0x5c;
    }
    function cat(x, y) {
      var r = new Uint8Array(x.length + y.length);
      r.set(x); r.set(y, x.length);
      return r;
    }
    return sha256bytes(cat(opad, sha256bytes(cat(ipad, msgBytes))));
  }

  // ---------------------------------------------------------- PBKDF2-SHA256
  // 缓存：同一本书、同一买家只会派生一次密钥。
  // 实测 10 万次迭代纯 JS 要 669ms，5 万次 351ms，配合缓存用户感知不到。
  var _pbkdf2Cache = Object.create(null);

  function pbkdf2Sha256(passBytes, saltBytes, iterations, dkLen) {
    var hLen = 32;
    var blocks = Math.ceil(dkLen / hLen);
    var out = new Uint8Array(blocks * hLen);
    for (var b = 1; b <= blocks; b++) {
      var saltWithIdx = new Uint8Array(saltBytes.length + 4);
      saltWithIdx.set(saltBytes);
      saltWithIdx[saltBytes.length]     = (b >>> 24) & 255;
      saltWithIdx[saltBytes.length + 1] = (b >>> 16) & 255;
      saltWithIdx[saltBytes.length + 2] = (b >>> 8) & 255;
      saltWithIdx[saltBytes.length + 3] = b & 255;
      var u = hmacSha256(passBytes, saltWithIdx);
      var t = new Uint8Array(u);
      for (var i = 1; i < iterations; i++) {
        u = hmacSha256(passBytes, u);
        for (var j = 0; j < hLen; j++) t[j] ^= u[j];
      }
      out.set(t.subarray(0, hLen), (b - 1) * hLen);
    }
    return out.subarray(0, dkLen);
  }

  function pbkdf2Cached(passBytes, saltBytes, iterations, dkLen) {
    var ck = iterations + ':' + dkLen + ':' +
             toHex(sha256bytes(passBytes)) + ':' + toHex(sha256bytes(saltBytes));
    var hit = _pbkdf2Cache[ck];
    if (hit) return hit;
    var v = pbkdf2Sha256(passBytes, saltBytes, iterations, dkLen);
    _pbkdf2Cache[ck] = v;
    return v;
  }

  // ---------------------------------------------------------- base64
  var B64C = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  function b64ToBytes(s) {
    s = String(s).replace(/[^A-Za-z0-9+/]/g, '');
    var pad = (4 - (s.length % 4)) % 4;
    s += '==='.slice(0, pad);
    var out = [];
    for (var i = 0; i < s.length; i += 4) {
      var n = (B64C.indexOf(s[i]) << 18) | (B64C.indexOf(s[i+1]) << 12) |
              ((s[i+2] === '=' ? 0 : B64C.indexOf(s[i+2])) << 6) |
              (s[i+3] === '=' ? 0 : B64C.indexOf(s[i+3]));
      out.push((n >>> 16) & 255);
      if (s[i+2] !== '=') out.push((n >>> 8) & 255);
      if (s[i+3] !== '=') out.push(n & 255);
    }
    return new Uint8Array(out);
  }

  function utf8Bytes(str) {
    if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(str);
    var out = [], i, c;
    for (i = 0; i < str.length; i++) {
      c = str.charCodeAt(i);
      if (c < 0x80) out.push(c);
      else if (c < 0x800) out.push(0xc0 | (c >> 6), 0x80 | (c & 63));
      else if (c < 0xd800 || c >= 0xe000)
        out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
      else {
        i++;
        c = 0x10000 + (((c & 0x3ff) << 10) | (str.charCodeAt(i) & 0x3ff));
        out.push(0xf0 | (c >> 18), 0x80 | ((c >> 12) & 63),
                 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
      }
    }
    return new Uint8Array(out);
  }

  function utf8Decode(bytes) {
    if (typeof TextDecoder !== 'undefined') return new TextDecoder().decode(bytes);
    var s = '', i = 0, b;
    while (i < bytes.length) {
      b = bytes[i++];
      if (b < 0x80) s += String.fromCharCode(b);
      else if (b < 0xe0) s += String.fromCharCode(((b & 31) << 6) | (bytes[i++] & 63));
      else if (b < 0xf0)
        s += String.fromCharCode(((b & 15) << 12) | ((bytes[i++] & 63) << 6) | (bytes[i++] & 63));
      else {
        var cp = ((b & 7) << 18) | ((bytes[i++] & 63) << 12) |
                 ((bytes[i++] & 63) << 6) | (bytes[i++] & 63);
        cp -= 0x10000;
        s += String.fromCharCode(0xd800 + (cp >> 10), 0xdc00 + (cp & 1023));
      }
    }
    return s;
  }

  // ---------------------------------------------------------- 主流程

  // ---------------------------------------------------------- 字节拼接
  // 注意：hmacSha256 内部有个同名局部函数 cat，作用域不互通，
  // 章节加密这边必须用自己的一份。
  function concatBytes(x, y) {
    var r = new Uint8Array(x.length + y.length);
    r.set(x); r.set(y, x.length);
    return r;
  }

  function normalizeUnlockCode(code) {
    // 与 Python normalize_unlock_code 逐字一致：去空白/连字符、转小写。
    if (code === null || code === undefined) return '';
    return String(code).replace(/\s+/g, '').replace(/-/g, '').toLowerCase();
  }

  function deriveKey(buyer, order, fp, salt, iterations, unlockCode) {
    var pass;
    if (unlockCode === undefined || unlockCode === null) {
      // v1 旧派生，仅供内部兼容路径；decryptPackage 不走这里。
      pass = utf8Bytes(buyer + '|' + order + '|' + fp);
    } else {
      var code = normalizeUnlockCode(unlockCode);
      if (!code) throw new Error('UNLOCK_CODE_REQUIRED');
      pass = utf8Bytes('ebook-drm-v2|' + buyer + '|' + order + '|' + fp + '|' + code);
    }
    return pbkdf2Cached(pass, salt, iterations, 32);
  }

  function splitKeys(master, scope) {
    return {
      enc: hmacSha256(master, utf8Bytes('ebook-drm-v2|' + scope + '|enc')),
      mac: hmacSha256(master, utf8Bytes('ebook-drm-v2|' + scope + '|mac'))
    };
  }

  function constTimeEqual(a, b) {
    if (!a || !b || a.length !== b.length) return false;
    var diff = 0;
    for (var i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
    return diff === 0;
  }

  function decryptPackage(pkg, unlockCode) {
    if (!pkg || !pkg.ct) throw new Error('缺少加密数据包');
    if (pkg.v !== 2 || pkg.alg !== 'chacha20-pbkdf2-sha256-hmac-v2' || !pkg.mac) {
      // v1 旧包无 MAC 且与解锁码零绑定，新读者拒绝（fail-closed，不兼容）。
      throw new Error('LEGACY_PACKAGE');
    }
    if (!normalizeUnlockCode(unlockCode)) throw new Error('UNLOCK_CODE_REQUIRED');
    var salt = b64ToBytes(pkg.salt);
    var nonce = b64ToBytes(pkg.nonce);
    var ct = b64ToBytes(pkg.ct);
    var iter = parseInt(pkg.iter, 10) || 50000;
    var master = deriveKey(pkg.buyer, pkg.order, pkg.fp, salt, iter, unlockCode);
    var keys = splitKeys(master, 'package');
    // AAD 与 Python _package_aad 逐字一致，公开参数全钉进 MAC。
    var aad = utf8Bytes('ebook-drm-v2|package|' + pkg.buyer + '|' + pkg.order +
                        '|' + pkg.fp + '|' + iter + '|' + pkg.salt +
                        '|' + pkg.nonce + '|');
    var wantMac = hmacSha256(keys.mac, concatBytes(aad, ct));
    if (!constTimeEqual(wantMac, b64ToBytes(pkg.mac))) {
      throw new Error('DECRYPT_FAILED');
    }
    var plain = chacha20(keys.enc, nonce, ct, 0);
    if (toHex(sha256bytes(plain)) !== pkg.fp) {
      throw new Error('DECRYPT_FAILED');
    }
    return JSON.parse(utf8Decode(plain));
  }

  function verifyWatermark(pkg, secret) {
    // 浏览器端无法知道 secret，水印校验只能在服务端做。
    // 这里只做结构自检，防止有人把 buyer/order 改掉后还显示成"已授权"。
    return !!(pkg && pkg.wm && pkg.buyer && pkg.order && pkg.fp);
  }


  /* 章节级加解密：同一本书同一订单，每章独立密钥（混入章节号），
     baseKey 本身已混入该章解锁码。v2 载荷 = 0x02||nonce||ct||mac32，
     旧格式（无版本字节、无 MAC）直接拒绝。 */
  function chapterKey(baseKey, chapter) {
    var tag = utf8Bytes('|chapter|' + String(chapter));
    return sha256bytes(concatBytes(baseKey, tag)).slice(0, 32);
  }

  function encryptBytes(key, plainBytes, nonce) {
    return chacha20(key, nonce, plainBytes, 0);
  }

  function decryptChapter(b64, baseKey, chapter) {
    if (!b64) throw new Error('BAD_CHAPTER_PAYLOAD');
    var raw = b64ToBytes(b64);
    if (raw.length < 1 + 12 + 32 || raw[0] !== 2) {
      throw new Error('LEGACY_CHAPTER_PAYLOAD');
    }
    var nonce = raw.slice(1, 13);
    var ct = raw.slice(13, raw.length - 32);
    var mac = raw.slice(raw.length - 32);
    var keys = splitKeys(chapterKey(baseKey, chapter), 'chapter');
    var head = utf8Bytes('ebook-drm-v2|chapter|' + String(chapter) + '|');
    var wantMac = hmacSha256(keys.mac, concatBytes(concatBytes(head, nonce), ct));
    if (!constTimeEqual(wantMac, mac)) throw new Error('DECRYPT_FAILED');
    return utf8Decode(chacha20(keys.enc, nonce, ct, 0));
  }

  var EbookDRM = {
    chacha20: chacha20,
    sha256Hex: function (bytes) { return toHex(sha256bytes(bytes)); },
    hmacSha256Hex: function (k, m) { return toHex(hmacSha256(utf8Bytes(k), utf8Bytes(m))); },
    pbkdf2: pbkdf2Sha256,
    decryptPackage: decryptPackage,
    deriveKey: deriveKey,
    normalizeUnlockCode: normalizeUnlockCode,
    bytesToHex: toHex,
    verifyWatermark: verifyWatermark,
    decryptChapter: decryptChapter,
    chapterKey: chapterKey,
    b64ToBytes: b64ToBytes,
    utf8Bytes: utf8Bytes,
    utf8Decode: utf8Decode,

    /* 挂载：解出 DATA 后回调，调用方用它替换全局 DATA 并启动阅读器 */
    mount: function (opt) {
      var pkg = opt.pkg;
      var onReady = opt.onReady || function () {};
      var onError = opt.onError || function (e) { console.error(e); };
      var t0 = Date.now();
      try {
        var data = decryptPackage(pkg, opt.unlockCode);
        if (opt.stats) {
          opt.stats.ms = Date.now() - t0;
          opt.stats.chapters = (data.chapters || []).length;
        }
        onReady(data);
        return true;
      } catch (e) {
        var code = e && e.message;
        var msg = (code === 'DECRYPT_FAILED' || code === 'UNLOCK_CODE_REQUIRED')
          ? '解锁码不正确或未输入，无法打开本书。请确认卖家交付的解锁码后重试。'
          : (code === 'LEGACY_PACKAGE'
            ? '这是旧版加密包，已不再支持，请联系卖家重新获取新版文件。'
            : ('打开失败：' + (code ? code : e)));
        onError(new Error(msg));
        return false;
      }
    }
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = EbookDRM;
  global.EbookDRM = EbookDRM;

})(typeof window !== 'undefined' ? window : globalThis);
