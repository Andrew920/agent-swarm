//! The server sends timestamps as Python prints them (`2026-12-06 13:21:52.123+00:00`). The app
//! only needs "how long ago" and a local clock time, so it parses them by hand.

use std::time::{SystemTime, UNIX_EPOCH};

/// Seconds since the Unix epoch.
pub fn parse(ts: &str) -> Option<f64> {
    let ts = ts.trim().replace('T', " ");
    let (date, rest) = ts.split_once(' ')?;
    let mut d = date.split('-').map(|x| x.parse::<i64>().ok());
    let (y, m, day) = (d.next()??, d.next()??, d.next()??);
    // Offset: the last '+' or '-' after the time.
    let (clock, offset) = match rest.rfind(['+', '-']) {
        Some(i) if i > 0 => (&rest[..i], &rest[i..]),
        _ => (rest.trim_end_matches('Z'), "+00:00"),
    };
    let mut c = clock.split(':');
    let (h, min) = (c.next()?.parse::<f64>().ok()?, c.next()?.parse::<f64>().ok()?);
    let sec = c.next().and_then(|x| x.parse::<f64>().ok()).unwrap_or(0.0);
    let sign = if offset.starts_with('-') { -1.0 } else { 1.0 };
    let mut o = offset[1..].split(':');
    let off = o.next().and_then(|x| x.parse::<f64>().ok()).unwrap_or(0.0) * 3600.0
        + o.next().and_then(|x| x.parse::<f64>().ok()).unwrap_or(0.0) * 60.0;
    let days = days_from_civil(y, m, day) as f64;
    Some(days * 86400.0 + h * 3600.0 + min * 60.0 + sec - sign * off)
}

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * ((m + 9) % 12) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0)
}

/// "now", "5m", "3h", "2d".
pub fn ago(ts: Option<&str>) -> String {
    let Some(t) = ts.and_then(parse) else { return String::new() };
    let s = (now() - t).max(0.0);
    match s {
        s if s < 60.0 => "now".into(),
        s if s < 3600.0 => format!("{}m", (s / 60.0) as i64),
        s if s < 86400.0 => format!("{}h", (s / 3600.0) as i64),
        s => format!("{}d", (s / 86400.0) as i64),
    }
}

/// Local wall-clock "14:05" for a timestamp. macOS gives the local offset through `date`
/// once; until then (or if it fails) times show in UTC.
pub fn clock(ts: Option<&str>) -> String {
    let Some(t) = ts.and_then(parse) else { return String::new() };
    let local = t + offset();
    let secs = local.rem_euclid(86400.0) as i64;
    format!("{:02}:{:02}", secs / 3600, secs / 60 % 60)
}

fn offset() -> f64 {
    use std::sync::OnceLock;
    static OFFSET: OnceLock<f64> = OnceLock::new();
    *OFFSET.get_or_init(|| {
        let out = std::process::Command::new("date").arg("+%z").output().ok();
        let z = out.map(|o| String::from_utf8_lossy(&o.stdout).trim().to_owned()).unwrap_or_default();
        if z.len() != 5 {
            return 0.0;
        }
        let sign = if z.starts_with('-') { -1.0 } else { 1.0 };
        let h: f64 = z[1..3].parse().unwrap_or(0.0);
        let m: f64 = z[3..5].parse().unwrap_or(0.0);
        sign * (h * 3600.0 + m * 60.0)
    })
}

pub fn duration(seconds: Option<i64>) -> String {
    match seconds {
        None => String::new(),
        Some(s) if s < 60 => format!("{s}s"),
        Some(s) => format!("{}m {}s", s / 60, s % 60),
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn parses_python_timestamps() {
        let a = super::parse("2026-12-06 13:21:52.5+00:00").unwrap();
        let b = super::parse("2026-12-06 14:21:52.5+01:00").unwrap();
        assert!((a - b).abs() < 1e-6);
        assert!((super::parse("1970-01-01 00:01:00+00:00").unwrap() - 60.0).abs() < 1e-6);
    }
}
