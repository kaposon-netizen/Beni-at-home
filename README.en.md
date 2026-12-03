# Beni@home 小贝在家

[中文](README.md) · v1.0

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

## Feature status in v1.0

| Feature | Available today and limits of verification |
| --- | --- |
| Console and remote control | Native browser WebRTC handles the main camera and telemetry. The web controls, gamepad and paired handheld share control of Beni. Standing up, folding into the stowed position and basic driving have been observed on hardware. Jumps and flips depend on firmware, state and device acknowledgments. |
| Album and journal | Beni@home selects photos automatically and saves preview clips on the Mac for immediate playback. The album can request HD recording on Beni and prefers an imported original. Export originals using the manufacturer's tools. The journal saves a five-second clip for each recorded event. Entries retain text and images when footage is insufficient. Both views support member filters and natural-language text searches. |
| Conversation, memory and accessories | Beni@home captures speech through Beni’s microphone, transcribes it locally and cross-checks movement commands. It supports short-term conversation history, shared household memories and individual memories. Beni’s eye lights and the LT1 pixel display can show expressions and icons during conversation. Audio requires separate pairing. The release audio adapter has passed simulated transport tests and awaits a hardware retest. |
| Object finding and navigation | Beni can survey a room before anyone names the missing object. When asked, it searches saved images. If the user accepts guidance, it checks the landmark and looks for the object again. Optional Qwen-Drive reviews route images. Distance measurements to a landmark have been recorded with Beni stationary, using its main camera. The software can receive and replay body-mounted stereo imagery and high-rate telemetry, and includes localization algorithms. Continuous stereo mapping on a real Beni, autonomous arrival at a waypoint and stopping there reliably still need hardware validation. |
| Home guardian | Users can start or stop an inspection from the web console, by authorized voice command or through a paired personal WeChat ClawBot. For now, a person moves Beni to each calibrated checkpoint. The service checks the scene and saves visual evidence. It sends alerts through WeChat first, with SMS as a fallback. Delivery depends on the user’s settings and the notification service. |
| Games and parties | Red Light, Green Light, a family challenge wheel and Show and Tell support camera or spoken cues. Full-length multiplayer sessions await field validation. |
| Automatic return to the charging dock | Planned, dependent on a compatible dock and manufacturer interfaces. |

## Start on a Mac

1. Keep the source in a permanent folder on an Apple Silicon Mac. Double-click `Install-Beni.command` and follow the prompts for the command-line tools and Homebrew. Models and robot voice support are optional downloads.
2. Open `~/Applications/Beni@home.app` or run `./Start-Beni.command` from the source directory. Switch between English and Chinese in the top bar of the [local console](http://127.0.0.1:8765).
3. Enable SDK mode in the manufacturer's app and export your credentials. In **Settings → About → SDK credentials**, import the file, then choose **Connect Beni**. Start preview separately. The device and firmware must support the SDK features you use. Video preview also requires a browser that can decode H.265.
4. In **AI features → AI settings**, choose installed local models or configure a cloud service. For a handheld, double-click `Install-Beni-Remote.command`, then pair it under **Accessories**. For Android build and usage instructions, see the [Beni Remote guide](family/xfj/README.md).

The console language switch also saves the conversation language for Whisper transcription, replies and local speech synthesis. English wake words and motion commands still require hardware validation.

## Local models

The Mac installer offers two independent downloads. Both are optional.

| Installer option | Models and their roles |
| --- | --- |
| Text and vision | `qwen3.5:4b` (Chinese) and `gemma4:e2b` (English) handle local conversation and album selection. `openbmb/minicpm-v4.7:1b` interprets live scenes. |
| Robot voice | Zipformer WenetSpeech 3.3M detects the wake word. Silero VAD detects speech boundaries. `mlx-community/whisper-small-mlx` transcribes Mandarin and `sherpa-onnx-paraformer-zh-small-2024-03-09` provides a second transcription for command checks. `mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit` speaks the reply. |

Chinese conversation and album selection default to `qwen3.5:4b`. English uses the multimodal `gemma4:e2b` model. Manual text, vision and voice selections in AI settings persist across language changes. Choose the default option to follow the console language again.

Ordinary conversation uses the speech transcript. Ask “What am I holding?” and Beni opens the preview on demand, takes a fresh frame and uses the vision model to answer. If the object is unclear, Beni says so. For “Who am I?”, Beni names a household member only when their enrolled identity matches.

On a Mac with more unified memory and GPU capacity, try a larger model such as `qwen3.5:9b` for text and visual questions. You can keep the smaller reply model for faster conversation. With Beni@home running, download to its Ollama instance, then choose the new model under **AI features → AI settings** and save. [Qwen3.5 9B model card](https://ollama.com/library/qwen3.5:9b)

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

Make `llama-server` executable and restart the family service. When all three files are present, the service starts local inference on port `11437` with the alias `qwen-drive-4b`. The navigation model selection is independent of the console language.

## Credentials and privacy

On first startup, the services create an owner-only UTF-8 JSON file at:

`~/Library/Application Support/Beni@home/config.json`

| Section | Fields and behavior |
| --- | --- |
| `sdk` | Device address, pairing ID and key from the manufacturer’s app. Import or replace them under **Settings → About → SDK credentials**. |
| `models` | `local`, `vision`, and `voice` select installed local models. Empty IDs use runtime defaults. Set `mode` to `hybrid` or `local`. For cloud use, set `provider`, `cloud_model`, and `api_key`. A separate `cloud_voice` model is optional. Edit these under **AI features → AI settings**. |
| `cloud_defaults` | Optional Ark configuration used with `models.provider` set to `existing`. Disabled on a fresh installation. |

For example, select `openai` as the provider and enter a model ID available to your account and your own API key. Local-only mode requires no cloud key. The console shows whether a key has been saved and keeps its value hidden. You can also edit the file directly. Restart the family service after manual model edits. The SDK rereads credentials on the next connection. This plaintext file is created with mode `0600`. The repository includes a [blank example](beni-config.example.json).

On upgrade, initial setup imports the legacy SDK export and any existing Beni family-service settings. Values already saved in the current configuration take precedence. Unconfigured API keys remain empty.

Photos, audio, facial features, voiceprints, memories and family records are processed on household devices and the Mac. Local-only chat disables cloud inference and live news and weather lookup. Hybrid mode may send a filtered question and relevant public text context to the selected provider. Guardian notifications require separate authorization. Beni@home sends media to WeChat only when the paired account requests it using the corresponding alert ID. Use Beni’s voice calling on a trusted home network because its media channel has no separate encryption.

## License

Original Beni@home code is licensed under [Apache-2.0](LICENSE). Downloaded libraries and models retain their own terms. Device names and trademarks belong to their respective owners. See the [manufacturer's SDK](https://github.com/Mondo-Robotics/Beni-SDK) for protocol and hardware support.
