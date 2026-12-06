//! Voice intake: talk a task through with GPT-Live before it starts.
//!
//! One thread per session owns the WebSocket to the board's relay (`/api/voice`, which holds the
//! OpenAI key) and macOS's voice-processing audio unit, which records the mic and plays the reply
//! through one unit so the echo of the speakers is cancelled. Microphone audio goes out as 24 kHz
//! PCM16 in 40 ms chunks; transcripts, the live spec and the started task come back into `App`.

use std::collections::VecDeque;
use std::net::TcpStream;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, TryRecvError, channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use rune::AppHandle;
use serde::Deserialize;
use serde_json::{Value, json};
use tungstenite::stream::MaybeTlsStream;
use tungstenite::{Message, WebSocket};

use crate::App;

pub const RATE: u32 = 24_000;
const CHUNK: usize = 960; // 40 ms
/// GPT-Live's price per session minute, for the running estimate.
pub const PRICE_PER_MINUTE: f64 = 0.05;

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Spec {
    pub title: String,
    pub goal: String,
    pub brief: String,
    pub acceptance: Vec<String>,
    pub open_questions: Vec<String>,
}

#[derive(Clone, Copy, PartialEq)]
pub enum Who {
    You,
    Agent,
    Note,
}

#[derive(Clone, PartialEq)]
pub enum Phase {
    Connecting,
    Live,
    Ending,
    Ended(String),
}

/// What the window shows about the session.
pub struct Talk {
    pub phase: Phase,
    pub started: Instant,
    pub live_since: Option<Instant>,
    pub turns: Vec<(Who, String)>,
    pub spec: Spec,
    pub task: Option<i64>,
    pub muted: bool,
    ctl: Control,
}

impl Talk {
    pub fn seconds(&self) -> u64 {
        self.live_since.map(|t| t.elapsed().as_secs()).unwrap_or(0)
    }

    pub fn cost(&self) -> f64 {
        self.seconds() as f64 / 60.0 * PRICE_PER_MINUTE
    }

    pub fn active(&self) -> bool {
        !matches!(self.phase, Phase::Ended(_))
    }

    pub fn create_task(&self) {
        let _ = self.ctl.tx.send(Ctl::Json(json!({ "type": "swarm.create" }).to_string()));
    }

    pub fn end(&mut self) {
        if self.active() {
            self.phase = Phase::Ending;
            self.ctl.stop.store(true, Ordering::SeqCst);
        }
    }

    pub fn set_muted(&mut self, muted: bool) {
        self.muted = muted;
        self.ctl.muted.store(muted, Ordering::SeqCst);
    }

    fn heard(&mut self, who: Who, delta: &str) {
        match self.turns.last_mut() {
            Some((w, text)) if *w == who => text.push_str(delta),
            _ => self.turns.push((who, delta.to_owned())),
        }
    }
}

impl Drop for Talk {
    fn drop(&mut self) {
        self.ctl.stop.store(true, Ordering::SeqCst);
    }
}

enum Ctl {
    Json(String),
}

struct Control {
    tx: Sender<Ctl>,
    stop: Arc<AtomicBool>,
    muted: Arc<AtomicBool>,
}

/// Start a session against the board at `base` (`https://…`).
pub fn start(base: &str, handle: AppHandle<App>) -> Talk {
    let (tx, rx) = channel();
    let stop = Arc::new(AtomicBool::new(false));
    let muted = Arc::new(AtomicBool::new(false));
    let url = format!("{}/api/voice", base.replacen("https://", "wss://", 1).replacen("http://", "ws://", 1));
    let (s, m) = (stop.clone(), muted.clone());
    std::thread::Builder::new()
        .name("swarm-voice".into())
        .spawn(move || {
            let result = run(&url, rx, &s, &m, &handle);
            handle.update(move |s: &mut App, tx| {
                let opened = s.talk.as_ref().and_then(|t| t.task);
                if let Some(t) = s.talk.as_mut() {
                    t.phase = Phase::Ended(match result {
                        Ok(reason) => reason,
                        Err(e) => format!("Voice failed: {e}"),
                    });
                }
                // A started task opens once the conversation is over.
                if let Some(id) = opened {
                    s.talk = None;
                    s.open_task(id, tx);
                }
            });
        })
        .expect("start the voice thread");
    Talk {
        phase: Phase::Connecting,
        started: Instant::now(),
        live_since: None,
        turns: Vec::new(),
        spec: Spec::default(),
        task: None,
        muted: false,
        ctl: Control { tx, stop, muted },
    }
}

fn connect(url: &str) -> Result<WebSocket<MaybeTlsStream<TcpStream>>, String> {
    let (mut ws, _) = tungstenite::connect(url).map_err(|e| format!("can't reach the voice relay: {e}"))?;
    // Short reads let one thread both send microphone audio and receive the reply.
    let tcp = match ws.get_mut() {
        MaybeTlsStream::Plain(s) => s,
        MaybeTlsStream::Rustls(s) => s.get_mut(),
        _ => return Err("unexpected stream type".into()),
    };
    tcp.set_read_timeout(Some(Duration::from_millis(5))).map_err(|e| e.to_string())?;
    tcp.set_nodelay(true).ok();
    Ok(ws)
}

fn run(url: &str, rx: Receiver<Ctl>, stop: &AtomicBool, muted: &AtomicBool, handle: &AppHandle<App>) -> Result<String, String> {
    let mut ws = connect(url)?;
    let mic: Arc<Mutex<Vec<f32>>> = Arc::default();
    let speaker: Arc<Mutex<VecDeque<f32>>> = Arc::default();
    let _audio = audio::start(mic.clone(), speaker.clone())?;
    let mut closing_since: Option<Instant> = None;
    loop {
        if stop.load(Ordering::SeqCst) && closing_since.is_none() {
            closing_since = Some(Instant::now());
            send(&mut ws, json!({ "type": "session.close" }).to_string())?;
        }
        if closing_since.is_some_and(|t| t.elapsed() > Duration::from_secs(4)) {
            return Ok("Ended".into());
        }
        // Microphone → relay, 40 ms at a time.
        let chunk: Option<Vec<f32>> = {
            let mut m = mic.lock().unwrap();
            (m.len() >= CHUNK).then(|| m.drain(..CHUNK).collect())
        };
        if let Some(samples) = chunk {
            if !muted.load(Ordering::SeqCst) && closing_since.is_none() {
                let mut bytes = Vec::with_capacity(CHUNK * 2);
                for s in samples {
                    bytes.extend_from_slice(&((s.clamp(-1.0, 1.0) * 32767.0) as i16).to_le_bytes());
                }
                send(&mut ws, json!({ "type": "session.input_audio.append", "audio": B64.encode(bytes) }).to_string())?;
            }
            continue;
        }
        loop {
            match rx.try_recv() {
                Ok(Ctl::Json(text)) => send(&mut ws, text)?,
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => return Ok("Ended".into()),
            }
        }
        match ws.read() {
            Ok(Message::Text(text)) => {
                if let Some(reason) = event(&text, &speaker, handle) {
                    return Ok(reason);
                }
            }
            Ok(Message::Close(_)) => return Ok("Ended".into()),
            Ok(_) => {}
            Err(tungstenite::Error::Io(e)) if matches!(e.kind(), std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut) => {}
            Err(tungstenite::Error::ConnectionClosed) => return Ok("Ended".into()),
            Err(e) => return Err(e.to_string()),
        }
    }
}

fn send(ws: &mut WebSocket<MaybeTlsStream<TcpStream>>, text: String) -> Result<(), String> {
    ws.send(Message::text(text)).map_err(|e| e.to_string())
}

/// One relay event; `Some(reason)` when the session is over.
fn event(text: &str, speaker: &Mutex<VecDeque<f32>>, handle: &AppHandle<App>) -> Option<String> {
    let ev: Value = serde_json::from_str(text).ok()?;
    let delta = || ev["delta"].as_str().unwrap_or_default().to_owned();
    match ev["type"].as_str().unwrap_or_default() {
        "session.output_audio.delta" => {
            if let Ok(bytes) = B64.decode(ev["delta"].as_str().unwrap_or_default()) {
                let mut out = speaker.lock().unwrap();
                out.extend(bytes.chunks_exact(2).map(|b| i16::from_le_bytes([b[0], b[1]]) as f32 / 32768.0));
            }
        }
        "session.input_transcript.delta" => {
            // You started talking over the reply: stop playing what was already queued.
            speaker.lock().unwrap().clear();
            let d = delta();
            handle.update(move |s: &mut App, _| {
                if let Some(t) = s.talk.as_mut() {
                    t.heard(Who::You, &d);
                }
            });
        }
        "session.output_transcript.delta" => {
            let d = delta();
            handle.update(move |s: &mut App, _| {
                if let Some(t) = s.talk.as_mut() {
                    t.heard(Who::Agent, &d);
                }
            });
        }
        "session.started" => handle.update(|s: &mut App, _| {
            if let Some(t) = s.talk.as_mut() {
                t.phase = Phase::Live;
                t.live_since = Some(Instant::now());
            }
        }),
        "swarm.spec" => {
            let spec: Spec = serde_json::from_value(ev["spec"].clone()).unwrap_or_default();
            handle.update(move |s: &mut App, _| {
                if let Some(t) = s.talk.as_mut() {
                    t.spec = spec;
                }
            });
        }
        "swarm.task" => {
            let id = ev["id"].as_i64();
            handle.update(move |s: &mut App, tx| {
                if let Some(t) = s.talk.as_mut() {
                    t.task = id;
                    t.turns.push((Who::Note, format!("Task #{} started. It opens when you end the conversation.", id.unwrap_or_default())));
                    t.end();
                }
                s.sync.refresh();
                s.notice("Task started", tx);
            });
        }
        "swarm.notice" => {
            let text = ev["text"].as_str().unwrap_or_default().to_owned();
            handle.update(move |s: &mut App, _| {
                if let Some(t) = s.talk.as_mut() {
                    t.turns.push((Who::Note, text));
                }
            });
        }
        "error" => {
            let msg = ev["error"]["message"].as_str().unwrap_or("unknown error").to_owned();
            handle.update(move |s: &mut App, _| {
                if let Some(t) = s.talk.as_mut() {
                    t.turns.push((Who::Note, format!("Error: {msg}")));
                }
            });
        }
        "session.closed" => {
            let reason = match ev["reason"].as_str().unwrap_or_default() {
                "close_requested" => "Ended".to_owned(),
                "expired" => "The session reached its time limit".to_owned(),
                other => format!("Ended ({other})"),
            };
            return Some(reason);
        }
        _ => {}
    }
    None
}

#[cfg(target_os = "macos")]
mod audio {
    //! macOS voice processing: one VoiceProcessingIO unit records and plays at 24 kHz mono, with
    //! echo cancellation between the two.
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex};

    use coreaudio::audio_unit::audio_format::LinearPcmFlags;
    use coreaudio::audio_unit::render_callback::{self, data};
    use coreaudio::audio_unit::{AudioUnit, Element, IOType, SampleFormat, Scope, StreamFormat};
    use coreaudio::sys::kAudioOutputUnitProperty_EnableIO;

    pub struct Audio(AudioUnit);

    impl Drop for Audio {
        fn drop(&mut self) {
            let _ = self.0.stop();
        }
    }

    pub fn start(mic: Arc<Mutex<Vec<f32>>>, speaker: Arc<Mutex<VecDeque<f32>>>) -> Result<Audio, String> {
        fn err(what: &'static str) -> impl Fn(coreaudio::Error) -> String {
            move |e| format!("audio: {what}: {e:?}")
        }
        let mut unit = AudioUnit::new(IOType::VoiceProcessingIO).map_err(err("open voice processing"))?;
        unit.uninitialize().map_err(err("uninitialize"))?;
        unit.set_property(kAudioOutputUnitProperty_EnableIO, Scope::Input, Element::Input, Some(&1u32)).map_err(err("enable mic"))?;
        unit.set_property(kAudioOutputUnitProperty_EnableIO, Scope::Output, Element::Output, Some(&1u32)).map_err(err("enable speaker"))?;
        let format = StreamFormat {
            sample_rate: super::RATE as f64,
            sample_format: SampleFormat::F32,
            flags: LinearPcmFlags::IS_FLOAT | LinearPcmFlags::IS_PACKED,
            channels: 1,
        };
        unit.set_stream_format(format, Scope::Output, Element::Input).map_err(err("mic format"))?;
        unit.set_stream_format(format, Scope::Input, Element::Output).map_err(err("speaker format"))?;
        unit.initialize().map_err(err("initialize"))?;
        if std::env::var_os("SWARM_AUDIO_DRY_RUN").is_some() {
            return Ok(Audio(unit));
        }
        type Args = render_callback::Args<data::Interleaved<f32>>;
        unit.set_input_callback(move |args: Args| {
            if let Ok(mut m) = mic.lock() {
                m.extend_from_slice(&args.data.buffer[..args.num_frames]);
                // Never let an unsent backlog grow past two seconds.
                let excess = m.len().saturating_sub(super::RATE as usize * 2);
                m.drain(..excess);
            }
            Ok(())
        })
        .map_err(err("mic callback"))?;
        unit.set_render_callback(move |args: Args| {
            let mut out = speaker.lock();
            for sample in args.data.buffer.iter_mut().take(args.num_frames) {
                *sample = out.as_mut().ok().and_then(|o| o.pop_front()).unwrap_or(0.0);
            }
            Ok(())
        })
        .map_err(err("speaker callback"))?;
        unit.start().map_err(err("start"))?;
        Ok(Audio(unit))
    }
}

/// A session with sample content and no connection, for headless renders of the talk screen.
pub fn sample() -> Talk {
    let (tx, _) = channel();
    let t = Talk {
        phase: Phase::Live,
        started: Instant::now(),
        live_since: Some(Instant::now() - Duration::from_secs(83)),
        turns: vec![
            (Who::You, "I want a little tool where you paste a CSV and get a clean chart you can share.".into()),
            (Who::Agent, "Nice. Who's it for: you and the team, or anyone on the web? I'll assume no accounts and a public link.".into()),
            (Who::You, "Anyone. Free, no login. Bar and line charts are enough to start.".into()),
            (Who::Agent, "Got it. I'll have it check a 10,000-row file renders in under a second. Anything it must not do?".into()),
        ],
        spec: Spec {
            title: "CSV to shareable chart".into(),
            goal: "A free public page where anyone pastes a CSV and gets a bar or line chart with a share link.".into(),
            brief: "For anyone on the web, no accounts. Static site, no backend; links encode the data.".into(),
            acceptance: vec!["Pasting a CSV shows a chart".into(), "Share link reopens the same chart".into(), "10,000 rows render in under 1 s".into()],
            open_questions: vec!["Colour palette".into()],
        },
        task: None,
        muted: false,
        ctl: Control { tx, stop: Arc::default(), muted: Arc::default() },
    };
    t.ctl.stop.store(false, Ordering::SeqCst);
    t
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    #[test]
    fn voice_processing_takes_24k_mono_both_ways() {
        // Opens, configures and initializes the unit without starting the microphone.
        unsafe { std::env::set_var("SWARM_AUDIO_DRY_RUN", "1") };
        let audio = super::audio::start(Default::default(), Default::default());
        assert!(audio.is_ok(), "{:?}", audio.err());
    }
}

#[cfg(not(target_os = "macos"))]
mod audio {
    use std::collections::VecDeque;
    use std::sync::{Arc, Mutex};
    pub struct Audio;
    pub fn start(_: Arc<Mutex<Vec<f32>>>, _: Arc<Mutex<VecDeque<f32>>>) -> Result<Audio, String> {
        Err("voice needs macOS".into())
    }
}
