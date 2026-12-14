use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use body_home_guard_prototype::{
    ArduinoEvent, ArduinoLink, EventPump, GuardBody, GuardConfig, GuardShared, MemorySpeaker,
    SharedState, SimLink, now_ms,
};
use monoharness_body_sdk::{
    ActionExecuteParams, ActionId, ActorId, Audience, BodyDiscoverParams, BodyHandler,
    CapabilityId, OpaquePayload, PlaceId, ReceiptOutcome, Waist2Headers,
};
use serde_json::{Value, json};

struct Rig {
    body: GuardBody,
    state: SharedState,
    spoken: Arc<Mutex<Vec<String>>>,
}

/// Body + simulator + a background pump, like the live binary.
fn rig(cfg: GuardConfig) -> Rig {
    let (tx, rx) = mpsc::channel();
    let link: Arc<dyn ArduinoLink> = SimLink::new(tx);
    let state: SharedState = Arc::new(Mutex::new(GuardShared::default()));
    let mut pump = EventPump::new(cfg.clone(), Arc::clone(&link), Arc::clone(&state));
    thread::spawn(move || {
        for ev in rx {
            let _ = pump.handle(ev, now_ms());
        }
    });
    let speaker = MemorySpeaker::default();
    let spoken = Arc::clone(&speaker.spoken);
    let body = GuardBody::new(cfg, link, Box::new(speaker), Arc::clone(&state));
    // Wait for the simulated boot (HELLO -> CFG push -> CLOSE) to settle, as on real hardware.
    for _ in 0..200 {
        {
            let st = state.lock().expect("lock");
            if st.firmware.is_some() && st.door_open == Some(false) {
                break;
            }
        }
        thread::sleep(Duration::from_millis(5));
    }
    Rig {
        body,
        state,
        spoken,
    }
}

fn exec(body: &mut GuardBody, cap: &str, place: &str, payload: Value) -> ReceiptOutcome {
    let params = ActionExecuteParams {
        headers: Waist2Headers::new(format!("t-{cap}-{}", now_ms())),
        action_id: ActionId::new(format!("act-{cap}")),
        capability_id: CapabilityId::new(cap),
        places: vec![PlaceId::new(place)],
        audience: Audience::new([ActorId::new("guard:visitor"), ActorId::new("soul")]),
        payload: OpaquePayload::from_bytes(payload.to_string().into_bytes()),
        timeout_ms: None,
        h_act: None,
    };
    body.execute(params)
        .expect("execute")
        .receipt
        .expect("receipt")
        .outcome
}

#[test]
fn discover_lists_guard_capabilities_on_door_place() {
    let mut r = rig(GuardConfig::default());
    let res = r
        .body
        .discover(BodyDiscoverParams {
            headers: Waist2Headers::new("disc"),
            body_id: None,
        })
        .expect("discover");
    let ids: Vec<&str> = res.capabilities.iter().map(|c| c.id.as_str()).collect();
    for want in [
        "chat.speak",
        "guard.door_open",
        "guard.door_close",
        "guard.alarm",
        "guard.lcd",
        "guard.status",
    ] {
        assert!(ids.contains(&want), "missing {want} in {ids:?}");
    }
    assert_eq!(res.places, vec![PlaceId::new("guard:door")]);
    let speak = res
        .capabilities
        .iter()
        .find(|c| c.id.as_str() == "chat.speak")
        .expect("speak");
    assert!(speak.flags.communicative);
}

#[test]
fn speak_reaches_speaker() {
    let mut r = rig(GuardConfig::default());
    let out = exec(
        &mut r.body,
        "chat.speak",
        "guard:door",
        json!({"text": "Selamat siang, dengan siapa?"}),
    );
    assert_eq!(out, ReceiptOutcome::Done);
    assert_eq!(
        r.spoken.lock().expect("lock").as_slice(),
        ["Selamat siang, dengan siapa?"]
    );
}

#[test]
fn door_open_then_auto_close_returns_to_closed() {
    let cfg = GuardConfig {
        auto_close_secs: 1,
        ..GuardConfig::default()
    };
    let mut r = rig(cfg);
    assert_eq!(
        exec(&mut r.body, "guard.door_open", "guard:door", json!({})),
        ReceiptOutcome::Done
    );
    assert_eq!(r.state.lock().expect("lock").door_open, Some(true));
    thread::sleep(Duration::from_millis(1600));
    assert_eq!(
        r.state.lock().expect("lock").door_open,
        Some(false),
        "auto-close must relock"
    );
}

#[test]
fn manual_close_cancels_pending_auto_close_epoch() {
    let cfg = GuardConfig {
        auto_close_secs: 1,
        ..GuardConfig::default()
    };
    let mut r = rig(cfg);
    assert_eq!(
        exec(&mut r.body, "guard.door_open", "guard:door", json!({})),
        ReceiptOutcome::Done
    );
    assert_eq!(
        exec(&mut r.body, "guard.door_close", "guard:door", json!({})),
        ReceiptOutcome::Done
    );
    // Re-open without auto close; the first timer must not slam it shut.
    assert_eq!(
        exec(
            &mut r.body,
            "guard.door_open",
            "guard:door",
            json!({"auto_close_secs": 0})
        ),
        ReceiptOutcome::Done
    );
    thread::sleep(Duration::from_millis(1500));
    assert_eq!(r.state.lock().expect("lock").door_open, Some(true));
}

#[test]
fn foreign_place_is_refused() {
    let mut r = rig(GuardConfig::default());
    assert_eq!(
        exec(&mut r.body, "guard.door_open", "tg:dm:1", json!({})),
        ReceiptOutcome::Refused
    );
    assert_ne!(r.state.lock().expect("lock").door_open, Some(true));
}

#[test]
fn arrival_percept_is_addressed_with_owner_in_audience_and_debounced() {
    let cfg = GuardConfig {
        owner_actors: vec!["per_owner".to_owned()],
        owner_places: vec!["tg:dm:42".to_owned()],
        ..GuardConfig::default()
    };
    let (tx, _rx) = mpsc::channel();
    let link: Arc<dyn ArduinoLink> = SimLink::new(tx);
    let state: SharedState = Arc::new(Mutex::new(GuardShared::default()));
    let mut pump = EventPump::new(cfg, link, Arc::clone(&state));

    let t0 = 1_000_000;
    let p = pump.handle(
        ArduinoEvent::VisitorArrived {
            distance_cm: Some(18),
        },
        t0,
    );
    assert_eq!(p.len(), 1);
    let percept = &p[0];
    assert_eq!(percept.place, PlaceId::new("guard:door"));
    let aud = percept.audience.as_ref().expect("audience");
    for who in ["guard:visitor", "per_owner", "soul"] {
        assert!(
            aud.members.contains(&ActorId::new(who)),
            "audience lacks {who}"
        );
    }
    assert_eq!(percept.addressees, vec![ActorId::new("soul")]);
    let payload: Value = serde_json::from_slice(percept.payload.as_bytes()).expect("json");
    let text = payload["text"].as_str().expect("text");
    assert!(
        text.contains("HC-SR04") && text.contains("±18 cm") && text.contains("tg:dm:42"),
        "{text}"
    );

    // Still present -> no duplicate; leaves -> context percept; back within cooldown -> nothing.
    assert!(
        pump.handle(ArduinoEvent::VisitorArrived { distance_cm: None }, t0 + 500)
            .is_empty()
    );
    let left = pump.handle(ArduinoEvent::VisitorLeft, t0 + 9_000);
    assert_eq!(left.len(), 1);
    assert!(left[0].addressees.is_empty());
    assert!(
        pump.handle(
            ArduinoEvent::VisitorArrived { distance_cm: None },
            t0 + 10_000
        )
        .is_empty()
    );
    // After the cooldown a new visit is announced again.
    assert_eq!(pump.handle(ArduinoEvent::VisitorLeft, t0 + 12_000).len(), 1);
    assert_eq!(
        pump.handle(
            ArduinoEvent::VisitorArrived { distance_cm: None },
            t0 + 40_000
        )
        .len(),
        1
    );
}
