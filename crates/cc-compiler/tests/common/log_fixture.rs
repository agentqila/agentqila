//! The synthetic 150 KB tool log shared by `error_retention` and `levels` (compression diagnosis 2026-12-14).

#![allow(dead_code)]

/// A deterministic 32-bit LCG (no rand dependency, same bytes on every platform).
struct Lcg(u64);
impl Lcg {
    fn next(&mut self, n: u64) -> u64 {
        self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (self.0 >> 33) % n
    }
}

pub struct Fixture {
    pub text: String,
    pub errors: Vec<String>,
    pub frames: Vec<String>,
    pub first: String,
    pub last: String,
}

/// ~150 KB: 159 ERROR lines (every 8th followed by a 3-frame stack trace), long INFO/DEBUG noise in between.
pub fn fixture() -> Fixture {
    let mut r = Lcg(7);
    let svcs = ["api", "worker", "scheduler", "db-pool", "cache"];
    let first = "=== run 4711 started on host build-03 ===".to_string();
    let last = "=== run 4711 finished: exit code 1 ===".to_string();
    let mut lines = vec![first.clone()];
    let (mut errors, mut frames) = (Vec::new(), Vec::new());
    let mut size = first.len();
    let mut i = 0u64;
    while size < 150_000 || errors.len() < 159 {
        i += 1;
        let ts = format!("2026-12-14T10:{:02}:{:02}.{:03}Z", (i / 60) % 60, i % 60, r.next(1000));
        let svc = svcs[r.next(5) as usize];
        let line = if errors.len() < 159 && i % 6 == 0 {
            let e = format!("{ts} ERROR [{svc}] request req-{} failed: upstream returned 503.", 1000 + r.next(9000));
            errors.push(e.clone());
            e
        } else {
            let lvl = if r.next(4) == 0 { "DEBUG" } else { "INFO" };
            format!(
                "{ts} {lvl} [{svc}] handled request req-{} path=/v1/items status=200 took={}ms cache=miss key=user:{} trace={:016x}{:016x} span={:08x}",
                1000 + r.next(9000), r.next(900), r.next(500), r.next(u64::MAX >> 1), r.next(u64::MAX >> 1), r.next(1 << 32)
            )
        };
        size += line.len() + 1;
        let was_error = line.contains(" ERROR ");
        lines.push(line);
        if was_error && errors.len() % 8 == 0 {
            for d in 0..3 {
                let f = format!("    at com.example.{svc}.Handler{d}.run(Handler{d}.java:{})", 10 + r.next(400));
                size += f.len() + 1;
                frames.push(f.clone());
                lines.push(f);
            }
        }
        if size >= 150_000 && errors.len() >= 159 {
            break;
        }
    }
    lines.push(last.clone());
    Fixture { text: lines.join("\n"), errors, frames, first, last }
}
