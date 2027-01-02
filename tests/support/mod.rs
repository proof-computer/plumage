//! Stateless fake llama-server shared with the peer and lab tests.
//!
//! `/apply-template` names the context's `you`, message count and date.
//! `/tokenize` encodes them as three token ids. `/completion` reads them
//! back: fetch, argue, then a vote for that peer's colour.
//! The model keeps no conversation state between calls.
//! A delimiter probe is not a peer context. The prompt it returns contains
//! neither probe string, so the runtime keeps today's full render.
//!
//! [`spawn`] is the peer test: `p00` votes blue and `p01` votes red, so two
//! peers tie. [`spawn_lab`] is the three-peer lab: `p00` and `p01` vote blue,
//! `p02` votes red, and the argument text names the peer.

use axum::Json;
use axum::Router;
use axum::extract::State;
use axum::routing::post;
use serde_json::{Value, json};
use tokio::sync::mpsc::{self, UnboundedReceiver, UnboundedSender};

/// Blue for `p00` and any other id. Red for `p01`.
pub fn colour_for(peer_id: &str) -> &'static str {
    if peer_id == "p01" { "red" } else { "blue" }
}

#[derive(Clone)]
struct Palette {
    lab: bool,
    first_contexts: Option<UnboundedSender<Value>>,
}

// The peer tests call this. The lab test crate compiles this module too and does not.
#[allow(dead_code)]
pub async fn spawn() -> (String, tokio::task::JoinHandle<()>) {
    let (url, task, _) = spawn_recording().await;
    (url, task)
}

/// Observe the first inference context of each activation.
pub async fn spawn_recording() -> (
    String,
    tokio::task::JoinHandle<()>,
    UnboundedReceiver<Value>,
) {
    let (send, receive) = mpsc::unbounded_channel();
    let (url, task) = serve(Palette {
        lab: false,
        first_contexts: Some(send),
    })
    .await;
    (url, task, receive)
}

/// Blue for `p00` and `p01`, red for `p02`. The argument text names the peer.
// The lab test calls this. The peer test crate compiles this module too and does not.
#[allow(dead_code)]
pub async fn spawn_lab() -> (String, tokio::task::JoinHandle<()>) {
    serve(Palette {
        lab: true,
        first_contexts: None,
    })
    .await
}

async fn serve(palette: Palette) -> (String, tokio::task::JoinHandle<()>) {
    let router = Router::new()
        .route("/apply-template", post(apply_template))
        .route("/tokenize", post(tokenize))
        .route("/completion", post(completion))
        .with_state(palette);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}/", listener.local_addr().unwrap());
    let task = tokio::spawn(async move {
        axum::serve(listener, router).await.unwrap();
    });
    (url, task)
}

async fn apply_template(State(palette): State<Palette>, Json(request): Json<Value>) -> Json<Value> {
    let messages = request["messages"].as_array().expect("messages");
    let content = messages[1]["content"].as_str().expect("user content");
    let Ok(context) = serde_json::from_str::<Value>(content) else {
        return Json(json!({"prompt": "no-turn-delimiters"}));
    };
    let you = context["you"].as_str().expect("you");
    let date = context["date"].as_str().expect("date");
    let prompt = format!("{you} {} {date}", messages.len());
    if messages.len() == 2
        && let Some(send) = palette.first_contexts
    {
        // Observing the fake model is optional, and the receiver may have stopped.
        let _ = send.send(context);
    }
    Json(json!({"prompt": prompt}))
}

async fn tokenize(Json(request): Json<Value>) -> Json<Value> {
    let content = request["content"].as_str().unwrap_or("");
    let parts: Vec<_> = content.split_whitespace().collect();
    if let [you, count, date] = parts.as_slice()
        && !you.contains('{')
        && let Ok(count) = count.parse::<i32>()
        && count >= 0
        && let Ok(day) = date.parse::<plumage::day::Day>()
    {
        // Runtime-derived Liskov ids do not fit the compact palette token.
        // Keep their count and day; completion uses its default palette entry.
        let id = encode_peer(you).unwrap_or(0);
        return Json(json!({"tokens": [id, count, day.open_ms() / 86_400_000]}));
    }
    Json(json!({"tokens": [1]}))
}

async fn completion(State(palette): State<Palette>, Json(request): Json<Value>) -> Json<Value> {
    let prompt = request["prompt"].as_array().expect("prompt");
    let id = prompt.first().and_then(Value::as_i64).unwrap_or(0) as i32;
    let messages = prompt.get(1).and_then(Value::as_i64).unwrap_or(0);
    let you = decode_peer(id).unwrap_or_else(|| "p00".to_owned());
    let colour = if palette.lab {
        if you == "p02" { "red" } else { "blue" }
    } else {
        colour_for(&you)
    };
    let action = if messages <= 2 {
        let day_number = prompt.get(2).and_then(Value::as_u64).expect("day number");
        let day = plumage::day::Day::from_ms(day_number * 86_400_000);
        json!({"action": "fetch", "url": plumage::fetch::sources(&day, &you)[0]})
    } else if messages == 4 {
        json!({"action":"stance","prefer":[colour],"accept":[],"refuse":[],"cites":[]})
    } else if messages == 6 {
        let text = if palette.lab {
            format!("argument from {you}")
        } else {
            "today".to_owned()
        };
        json!({"action":"argue","text": text, "cites":[]})
    } else {
        json!({"action":"vote","colour": colour})
    };
    Json(json!({
        "content": action.to_string(),
        "truncated": false,
        "timings": {"predicted_n": 4},
        "tokens": [1, 2, 3, 4]
    }))
}

fn encode_peer(id: &str) -> Option<i32> {
    let bytes = id.as_bytes();
    if bytes.is_empty() || bytes.len() > 3 || !bytes.iter().all(u8::is_ascii) {
        return None;
    }
    let mut token = bytes.len() as i32;
    for (index, byte) in bytes.iter().enumerate() {
        token |= i32::from(*byte) << (8 * (index + 1));
    }
    Some(token)
}

fn decode_peer(token: i32) -> Option<String> {
    if token < 0 {
        return None;
    }
    let length = usize::try_from(token & 0xff).ok()?;
    if !(1..=3).contains(&length) {
        return None;
    }
    let mut bytes = Vec::with_capacity(length);
    for index in 0..length {
        bytes.push(((token >> (8 * (index + 1))) & 0xff) as u8);
    }
    String::from_utf8(bytes).ok()
}
