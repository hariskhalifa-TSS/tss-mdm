//! Agent self-update.
//!
//! Without this, a machine runs whatever agent version it was enrolled with, forever —
//! every later fix and feature reaches only devices enrolled after it shipped.
//!
//! Windows will not let a running .exe be overwritten, but it *will* let it be renamed.
//! So: download beside the installed copy, verify, rename the running exe out of the
//! way, move the new one into place, and exit. The scheduled task's 5-minute repeating
//! trigger starts the new one; no reboot and no installer involved.

use std::path::{Path, PathBuf};
use std::time::Duration;

use crate::{http, run_out, Conf};

/// Compare dotted numeric versions. Anything unparseable sorts as 0, so a malformed
/// advertisement can never look newer than what we're running.
fn is_newer(latest: &str, current: &str) -> bool {
    let parts = |v: &str| -> Vec<u64> {
        v.trim()
            .split(|c: char| !c.is_ascii_digit())
            .filter(|p| !p.is_empty())
            .map(|p| p.parse().unwrap_or(0))
            .collect()
    };
    let (a, b) = (parts(latest), parts(current));
    if a.is_empty() {
        return false;
    }
    for i in 0..a.len().max(b.len()) {
        let (x, y) = (a.get(i).copied().unwrap_or(0), b.get(i).copied().unwrap_or(0));
        if x != y {
            return x > y;
        }
    }
    false
}

fn sha256_hex(bytes: &[u8]) -> String {
    // Small, dependency-free SHA-256. The agent already pulls in TLS, but not a hashing
    // crate, and this runs at most once per update.
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut msg = bytes.to_vec();
    let bit_len = (bytes.len() as u64) * 8;
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for block in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for (i, c) in block.chunks_exact(4).enumerate() {
            w[i] = u32::from_be_bytes([c[0], c[1], c[2], c[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let (mut a, mut b, mut c, mut d) = (h[0], h[1], h[2], h[3]);
        let (mut e, mut f, mut g, mut hh) = (h[4], h[5], h[6], h[7]);
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g; g = f; f = e;
            e = d.wrapping_add(t1);
            d = c; c = b; b = a;
            a = t1.wrapping_add(t2);
        }
        for (i, v) in [a, b, c, d, e, f, g, hh].iter().enumerate() {
            h[i] = h[i].wrapping_add(*v);
        }
    }
    h.iter().map(|v| format!("{v:08x}")).collect()
}

/// Remove the previous version left behind by an earlier update.
pub fn clean_old(dir: &Path) {
    let _ = std::fs::remove_file(dir.join("tss-agent.old.exe"));
}

/// Download, verify and swap in a newer agent. Returns true if the caller should exit
/// so the scheduled task can start the new binary.
pub fn try_update(conf: &Conf, latest: &str, sha256: &str, url: &str, current: &str) -> bool {
    if !is_newer(latest, current) {
        return false;
    }
    let exe = match std::env::current_exe() {
        Ok(p) => p,
        Err(_) => return false,
    };
    let dir: PathBuf = match exe.parent() {
        Some(d) => d.to_path_buf(),
        None => return false,
    };

    // Fetch.
    let target = if url.is_empty() {
        format!("{}/downloads/TSS-MDM-Agent.exe", conf.server)
    } else {
        url.to_string()
    };
    let resp = match http().get(&target).timeout(Duration::from_secs(120)).call() {
        Ok(r) => r,
        Err(_) => return false,
    };
    let mut bytes: Vec<u8> = Vec::with_capacity(2 << 20);
    if std::io::copy(&mut resp.into_reader(), &mut bytes).is_err() {
        return false;
    }

    // Verify. An unsigned swap of our own executable is not something to do on trust:
    // without a matching hash we leave the working agent exactly where it is.
    if sha256.is_empty() || !sha256.eq_ignore_ascii_case(&sha256_hex(&bytes)) {
        return false;
    }

    let staged = dir.join("tss-agent.new.exe");
    if std::fs::write(&staged, &bytes).is_err() {
        return false;
    }

    // Ask the downloaded binary what it is. Guards against a server advertising a
    // version the file doesn't actually carry, which would otherwise loop forever.
    let reported = run_out(&staged.to_string_lossy(), &["--version"]);
    if !reported.contains(latest) {
        let _ = std::fs::remove_file(&staged);
        return false;
    }

    // Swap. Renaming a running image is allowed; overwriting it is not.
    let old = dir.join("tss-agent.old.exe");
    let _ = std::fs::remove_file(&old);
    if std::fs::rename(&exe, &old).is_err() {
        let _ = std::fs::remove_file(&staged);
        return false;
    }
    if std::fs::rename(&staged, &exe).is_err() {
        let _ = std::fs::rename(&old, &exe); // put the working agent back
        return false;
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_comparison() {
        assert!(is_newer("1.1.0", "1.0.0"));
        assert!(is_newer("1.0.1", "1.0.0"));
        assert!(is_newer("2.0", "1.9.9"));
        assert!(!is_newer("1.0.0", "1.0.0"));
        assert!(!is_newer("1.0.0", "1.1.0"));
        assert!(!is_newer("", "1.0.0"));          // nothing advertised
        assert!(!is_newer("garbage", "1.0.0"));   // unparseable never wins
        assert!(!is_newer("0.9", "1.0.0"));       // no silent downgrades
    }

    #[test]
    fn known_sha256_vectors() {
        assert_eq!(sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
        assert_eq!(sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        assert_eq!(sha256_hex(&vec![b'a'; 1000]),
            "41edece42d63e8d9bf515a9ba6932e1c20cbc9f5a5d134645adb5db1b9737ea3");
    }
}
