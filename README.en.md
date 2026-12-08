# Beni@home 小贝在家

[中文](README.md) · v1.2

Beni can follow someone as they move and keep them in frame. Beni@home aims to help the robot understand what it sees. Is a child just walking past the camera, or are they holding up a model they’ve just built? If they’re walking past, Beni can keep watching. If they’re showing off their work, that’s a moment worth pausing to record from start to finish.

Beni@home runs part of the image processing and conversational AI on the family’s Mac. Beni provides the camera view, picks up sound and moves. The Mac uses successive frames, audio and memories confirmed by family members to decide when to record, respond or wait quietly. Families can use Beni as a photographer or a companion to talk to. It can also help check designated household landmarks, host party games or remind everyone to look at the camera. Each household chooses which roles to enable and which data may leave home.

## Interface preview

**Mac console.** Camera preview, chassis and gimbal controls, and immediate pause share one screen. The screenshot was taken with Beni connected. The camera image and network address are redacted.

![Beni@home web console with preview and manual controls](docs/screenshots/console-en.png)

**Beni Remote on the handheld.** This screenshot shows the driving screen with both the Mac and Beni online. The top bar shows their connection states separately. Driving, gimbal control and immediate pause are all accessible from this screen. The camera view is masked.

<img src="docs/screenshots/remote-en.png" width="300" alt="Beni Remote driving screen on the handheld">

### Console features

These screenshots come from the running console. Household footage, identifying details and private records have been masked.

#### Automatic photography

![Automatic photography](docs/screenshots/capture-en.png)

#### Family album

![Family album](docs/screenshots/album-en.png)

#### Find an object

![Find an object](docs/screenshots/hunt-en.png)

#### Home guardian

![Home guardian](docs/screenshots/guardian-en.png)

#### Family challenge wheel

![Family challenge wheel](docs/screenshots/games-en.png)

## Five core goals

1. **Understand household scenes.** Recognize visible objects, people, activities and spatial relationships. Use personal memories when enrollment and matching support a member’s identity.
2. **Capture meaningful moments.** After a parent starts a session, select a subject, improve framing and save photos or clips. Repositioning Beni for a shot requires evidence of its location and confirmation that it has come to a stable stop.
3. **Interact through voice, light and movement.** Beni hears questions through its own microphone and uses recent conversation to answer follow-ups. Family members can interrupt, switch tasks or take over with the remote.
4. **Inspect the home.** Check configured places, save visual evidence of anything unusual for the family to review and notify the owner through authorized channels.
5. **Provide a handheld remote.** Let family members use the Beni Remote app for preview, driving, photography and voice interaction.

## Feature status in v1.2

| Feature | Available today and limits of verification |
| --- | --- |
| Console and remote control | Native browser WebRTC handles main and stereo camera streams plus telemetry (25 s handshake cap, 120 s SDP cooldown, 50 Hz joystick with 200 ms watchdog, focus-loss disarm and local `HttpOnly` session authentication). Web controls, gamepad and the paired handheld (Bonjour `.local:8773` pinned-certificate HTTPS, physical shutter toggle for console/handheld auto-photo and long-press voice Q&A / push-to-talk) share control of Beni. Standing up, folding and basic driving have been observed on hardware; jumps and flips depend on firmware, power flags, state and acknowledgments. |
| Album and journal | Supports multi-face enrollment matching in group shots, automatic photo selection, `<19 ms` pure-CPU rule-of-thirds / polar-orbit framing controllers (with `T1.5` one-sentence visual re-anchoring and short-occlusion working memory), playable-media postcondition checks and background-encoded preview clips on the Mac. The album can request HD recording on Beni and prefers imported originals. The journal saves a five-second clip per event, retaining text and images when footage is insufficient. Parent PIN lock protects storage cleanup, profiles, memories and settings. |
| Conversation, memory and accessories | Captures speech through Beni’s microphone, auto-resumes wake standby on SDK connect, streams transcription with SenseVoice INT8 (Whisper fallback) and cross-checks movement commands with Paraformer, filters bystander side-talk and numeric playback echo, and supports short-term context, household/member memories, 14-LED expressions and LT1 pixel icons. Audio requires separate pairing. |
| Object finding and navigation | Surveys rooms, searches saved frames, computes 6-DoF AprilTag 31–42 pose and horizontal planar range, runs `<19 ms` pure-CPU terminal landmark docking and `<15 ms` forward stereo braking preflight that holds the robot stopped when depth coverage is low or corridor cells are unobserved, evaluates IMU gravity-aligned 3D stereo clearance with separate forward and turn coverage checks that stop automatic movement when coverage is incomplete, estimates carpet rolling resistance via wheel-vs-visual RLS with counter-pitch gimbal stabilization, fuses wheel/gyro motion priors, rejects outliers via reverse PnP and closes loops around SE(3) anchor centers, with optional Qwen-Drive visual review. Stationary landmark ranging and offline clearance replay on real stereo captures are verified; supervised continuous stereo driving and autonomous waypoint stopping still require hardware sign-off. |
| Physical-alignment foundation (`embodied_core`) | Shared multi-rate control and safety foundation for household robots: `bodymanifest/1.0` embodiment profiles (active Beni wheeled-legged gimbal profile in the household service, plus an open-source MicroDuck bipedal reference fixture `microduck-open-ref` for cross-morphology validation), dual-channel `TS-MII` intents with time-anchored `RTC` cosine blending, capability-sealed `ControlContext` writable exclusively by the Physical Residual Bus (`PRB`), `<2 ms` Tier-1 `Graph-as-Policy` static validation (coordinate frames, limits, resource mutexes, observable-only predicates and anti-false-completion guards), `<15 ms` Tier-2 local physical twins, a four-level pure-code degradation ladder and PII-redacted `pa-ep/1.0` flight recording with counterfactual Brier probes (guarded by 26 `T0` safety regression gates). |
| Home guardian | Starts or stops from the web console, dual-factor enrolled adult voice (face + voiceprint) or a paired personal WeChat ClawBot, finalizing evidence clips before stopping. Alerts go to WeChat first with SMS fallback; unattended autonomous chassis patrol remains gated until live stereo navigation is verified on hardware. |
| Games and parties | Red Light, Green Light, a family challenge wheel and Show and Tell support camera or spoken cues. Full-length multiplayer sessions await field validation. |
| Automatic return to the charging dock | Planned for future releases, dependent on a compatible dock and manufacturer interfaces. |

## Start on a Mac

1. Keep the source in a permanent folder on an Apple Silicon Mac. Double-click `Install-Beni.command` and follow the prompts for the command-line tools and Homebrew. Models and robot voice support are optional downloads.
2. Open `~/Applications/Beni@home.app` or run `./Start-Beni.command` from the source directory (run `./Stop-Beni.command` to stop background services). Switch between English and Chinese in the top bar of the [local console](http://127.0.0.1:8765).
3. Enable SDK mode in the manufacturer's app and export your credentials. In **Settings → About → SDK credentials**, import the file, then choose **Connect Beni**. Start preview separately. The device and firmware must support the SDK features you use. Video preview also requires a browser that can decode H.265.
4. In **AI features → AI settings**, choose installed local models or configure a cloud service. For a handheld, double-click `Install-Beni-Remote.command`, then pair it under **Accessories**. For Android build and usage instructions, see the [Beni Remote guide](family/xfj/README.md).

The console language switch also saves the conversation language for Whisper transcription, replies and local speech synthesis. English wake words and motion commands still require hardware validation.

## Local models

The Mac installer offers two independent downloads. Both are optional.

| Installer option | Models and their roles |
| --- | --- |
| Text and vision | Qwen4-35B-A3B uses about 30 GB of weights including its 3-bit GGUF and F16 vision projector. A single llama.cpp instance serves text and images; 24 GB unified-memory Macs automatically share this resident instance (`BENI_UNIFIED_VOICE_LLM=1`) instead of loading duplicate chat weights. |
| Robot voice | Zipformer WenetSpeech 3.3M detects the wake word. Silero VAD detects speech boundaries. SenseVoice INT8 and `mlx-community/whisper-small-mlx` handle local transcription, while `sherpa-onnx-paraformer-zh-small-2024-03-09` provides an independent transcript for motion command checks. `mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit` speaks the reply. |

English and Chinese use the same Qwen4 instance for local chat, visual questions and intent review. One selector in AI settings applies to text, spoken replies and vision. Album selection can ask the warm model for a short verdict.

Ordinary conversation uses the speech transcript. Ask “What am I holding?” and Beni opens the preview on demand, takes a fresh frame and uses the vision model to answer. If the object is unclear, Beni says so. For “Who am I?”, Beni names a household member only when their enrolled identity matches.

You can select another installed multimodal Ollama model for all three tasks in **AI features → AI settings**.

```sh
OLLAMA_HOST=127.0.0.1:11436 ollama pull qwen3.5:9b
OLLAMA_HOST=127.0.0.1:11436 ollama list
```

### Optional navigation model: Qwen-Drive

Qwen-Drive-1.0-4B runs on the Mac and checks whether a visible door ahead is open and whether anything visibly blocks the path in the lower center of the image. It reports what it sees, including uncertainty. The navigation module combines this evidence with the target landmark ID, bearing and range to propose a next step. The control workflow handles motion authorization and arrival checks separately.

Set up this model separately by placing these three files under `family/data/navigation-model/`:

- `llama-b12623/llama-server`
- `Qwen-Drive-1.0-4B-Q4_K_M.gguf`
- `mmproj-Qwen-Drive-1.0-4B-F16.gguf`

Navigation uses the shared model by default. To test Qwen-Drive separately, set `BENI_START_DEDICATED_NAV_MODEL=1` and select the dedicated navigation model.

## Credentials and privacy

On first startup, the services create an owner-only UTF-8 JSON file at:

`~/Library/Application Support/Beni@home/config.json`

| Section | Fields and behavior |
| --- | --- |
| `sdk` | Device address, pairing ID and key from the manufacturer’s app. Import or replace them under **Settings → About → SDK credentials**. |
| `models` | `local`, `vision`, and `voice` select installed local models. Empty IDs use runtime defaults. Set `mode` to `hybrid` or `local`. For cloud use, set `provider`, `cloud_model`, and `api_key`. A separate `cloud_voice` model is optional. Edit these under **AI features → AI settings**. |
| `cloud_defaults` | Optional cloud defaults for this Mac, used when `models.provider` is `existing`. Disabled on a fresh installation. When switching providers in the console, configure the new provider’s model and key separately. |

For example, select `openai` as the provider and enter a model ID available to your account and your own API key. Local-only mode requires no cloud key. The console shows whether a key has been saved and keeps its value hidden. You can also edit the file directly. Restart the family service after manual model edits. The SDK rereads credentials on the next connection. This plaintext file is created with mode `0600`. The repository includes a [blank example](beni-config.example.json).

On upgrade, initial setup imports the legacy SDK export and any existing Beni family-service settings. Values already saved in the current configuration take precedence. Unconfigured API keys remain empty.

Photos, audio, facial features, voiceprints, memories and family records are processed on household devices and the Mac. The local console isolates cross-process requests with an `HttpOnly; SameSite=Strict` session cookie and supports a parent PIN lock across member profiles, memories, settings and data deletion. Local-only chat disables cloud inference and live news and weather lookup. Hybrid mode enforces bilingual (Chinese and English) PII blocking and credential redaction before sending allowed public questions and minimal text context to the selected provider. Guardian notifications require separate authorization. Beni@home sends media to WeChat only when the paired account requests it using the corresponding alert ID. Use Beni’s voice calling on a trusted home network because its media channel has no separate encryption.

Before writing embodied event logs to the Mac, Beni@home masks recognized credentials, LAN addresses, and common local paths. This includes paths with spaces in single quotes, double quotes, or no quotes.

## License

Original Beni@home code is licensed under [Apache-2.0](LICENSE). Downloaded libraries and models retain their own terms. Device names and trademarks belong to their respective owners. See the [manufacturer's SDK](https://github.com/Mondo-Robotics/Beni-SDK) for protocol and hardware support.
