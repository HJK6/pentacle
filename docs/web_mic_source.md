# Browser microphone

Grant microphone access over HTTPS or on localhost. When the browser can
name at least two physical inputs, **Settings → Microphone** lets you
choose one or use **System default**. The choice applies to chat recording
and supported review fields in this browser profile.

If the selected device is the only one left, the picker hides and the
selection stays active. If it disappears, the next recording uses the
default. A permission or busy-device error keeps the choice. Check the
browser’s site permissions or release the microphone in the other app,
then retry.

[Microphone preferences](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/microphone.js) use
`pentacle.next.mic` in browser storage. The [chat composer](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/composer.js)
and [review dictation](https://github.com/HJK6/pentacle-web/blob/main/renderer/next/question_dictation.js) use the
[browser recorder](https://github.com/HJK6/pentacle-web/blob/main/renderer/web_voice.js). The [room microphone](room_mic_conversation.md)
is a separate service.
