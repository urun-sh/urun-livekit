// Receive-only media leg: joins a session's SFU room with the public
// `@urun-sh/openai` SDK (headless WebRTC via werift) and copies the H.264 and
// Opus RTP packets and RTCP sender reports to stdout. Nothing is decoded here.
//
// stdin:  one JSON object per line: {"grant": <session.media sfu>} | {"pli": true}
// stdout: records of [type:u8][length:u32be][payload]
//         1 = video RTP packet, 2 = audio RTP packet, 3 = JSON event
import { createInterface } from 'node:readline'
import { joinRealtimeVideo, parseSessionMedia } from '@urun-sh/openai/realtime-video'
import { ensureNodeWebRTC } from '@urun-sh/core/internal'

// stdout carries the records, so SDK logging goes to stderr.
console.log = console.info = console.debug = console.warn = console.error

const VIDEO_RTP = 1
const AUDIO_RTP = 2
const EVENT = 3

function send(type, payload) {
  const header = Buffer.alloc(5)
  header.writeUInt8(type, 0)
  header.writeUInt32BE(payload.length, 1)
  process.stdout.write(Buffer.concat([header, payload]))
}

const event = (body) => send(EVENT, Buffer.from(JSON.stringify(body)))

// RTCP PLI needs the receiver that owns a track, which the SDK does not expose.
await ensureNodeWebRTC()
const connections = new Set()
const PeerConnection = globalThis.RTCPeerConnection
globalThis.RTCPeerConnection = class extends PeerConnection {
  constructor(config) {
    super(config)
    connections.add(this)
  }
}

let viewer
let videoTrack
const tapped = new Set()

function tap(kind, track) {
  if (!track || tapped.has(track)) return
  tapped.add(track)
  if (kind === 'video') videoTrack = track
  event({ event: 'track', kind })
  const type = kind === 'video' ? VIDEO_RTP : AUDIO_RTP
  track.onReceiveRtp.subscribe((rtp) => send(type, rtp.serialize()))
  track.onReceiveRtcp.subscribe((packet) => {
    const info = packet.senderInfo
    if (!info) return
    // 64-bit NTP timestamp (seconds since 1900, 32.32 fixed point).
    event({ event: 'sr', kind, ntp: Number(info.ntpTimestamp) / 2 ** 32, rtp: info.rtpTimestamp })
  })
}

function pictureLossIndication() {
  if (!videoTrack) return
  for (const connection of connections) {
    for (const receiver of connection.getReceivers()) {
      if (receiver.tracks?.includes(videoTrack)) void receiver.sendRtcpPLI(videoTrack.ssrc)
    }
  }
}

async function attach(sfu) {
  const media = parseSessionMedia({ type: 'session.media', sfu })
  if (!media) return event({ event: 'error', message: 'session.media carries no SFU grant' })
  if (viewer) return viewer.session.refreshGrant(media)
  viewer = joinRealtimeVideo(media)
  viewer.session.onPhase((phase) => event({ event: 'phase', phase }))
  for (const kind of ['video', 'audio']) {
    const stream = viewer.session.stream(kind)
    stream.on('track', (track) => tap(kind, track))
    tap(kind, stream.track)
  }
  event({ event: 'joined' })
}

const input = createInterface({ input: process.stdin })
let queue = Promise.resolve()
input.on('line', (line) => {
  queue = queue.then(async () => {
    const command = JSON.parse(line)
    if (command.grant) await attach(command.grant)
    else if (command.pli) pictureLossIndication()
  }).catch((error) => event({ event: 'error', message: String(error?.message ?? error) }))
})
input.on('close', async () => {
  viewer?.disconnect()
  process.exit(0)
})
