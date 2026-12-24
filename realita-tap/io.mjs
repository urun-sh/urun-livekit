// Packet input and output that a busy main thread, or a slow reader of stdout,
// does not hold up. The kernel holds about 90 full-size packets for a socket by
// default, less than a burst of four pictures, and drops the rest.
import dgram from 'node:dgram'
import { EventEmitter } from 'node:events'
import { syncBuiltinESMExports } from 'node:module'
import { Socket } from 'node:net'
import { Worker } from 'node:worker_threads'

// The thread owns the sockets and only moves datagrams, a batch per loop turn.
// It runs from its source, so it may use nothing from outside the function.
function socketThread(load) {
  const { parentPort } = load('node:worker_threads')
  const dgram = load('node:dgram')
  const sockets = new Map()
  let batch = []
  const flush = () => {
    parentPort.postMessage({ batch })
    batch = []
  }
  const open = (id, type) => {
    const socket = dgram.createSocket(type)
    const tell = (event, detail) => parentPort.postMessage({ id, event, detail })
    socket.on('message', (data, info) => {
      if (batch.push([id, data, info]) === 1) setImmediate(flush)
    })
    socket.on('listening', () => {
      // The kernel caps this at its own limit, which still doubles the default.
      try {
        socket.setRecvBufferSize(4 << 20)
      } catch {}
      tell('listening', socket.address())
    })
    socket.on('error', (error) => tell('error', error))
    socket.on('close', () => {
      sockets.delete(id)
      tell('close')
    })
    sockets.set(id, socket)
  }
  parentPort.on('message', ({ id, call, args }) => {
    if (call === 'open') open(id, ...args)
    else sockets.get(id)?.[call](...args)
  })
}

let thread
const sockets = new Map()

// The part of dgram.Socket that werift uses.
class ThreadSocket extends EventEmitter {
  #id = sockets.size ? Math.max(...sockets.keys()) + 1 : 1
  #address

  constructor(type) {
    super()
    if (!thread) {
      thread = new Worker(`(${socketThread})(require)`, { eval: true })
      thread.on('message', ({ batch, id, event, detail }) => {
        for (const [to, data, info] of batch ?? []) {
          sockets.get(to)?.emit('message', Buffer.from(data.buffer, data.byteOffset, data.length), info)
        }
        if (event) sockets.get(id)?.#told(event, detail)
      })
    }
    sockets.set(this.#id, this)
    this.#call('open', type)
  }

  #call(call, ...args) {
    thread.postMessage({ id: this.#id, call, args })
  }

  #told(event, detail) {
    if (event === 'listening') this.#address = detail
    if (event === 'close') sockets.delete(this.#id)
    this.emit(event, detail)
  }

  address() {
    return this.#address
  }

  bind(options) {
    this.#call('bind', options)
  }

  send(data, port, address, sent) {
    this.#call('send', data, port, address)
    sent?.()
  }

  close(closed) {
    if (closed) this.once('close', closed)
    this.#call('close')
  }
}

// Every socket opened from here on by its type alone, as werift does.
export function receiveOnThread() {
  const { createSocket } = dgram
  dgram.createSocket = (type, ...rest) =>
    typeof type === 'string' ? new ThreadSocket(type) : createSocket(type, ...rest)
  syncBuiltinESMExports()
}

// process.stdout blocks on a full pipe. This queues instead, up to about 5 s of
// media, for a reader that is held up.
const BACKLOG = 8 << 20
const stdout = new Socket({ fd: 1, readable: false, writable: true })

export const VIDEO_RTP = 1
export const AUDIO_RTP = 2
export const EVENT = 3

export function send(type, payload) {
  if (type !== EVENT && stdout.writableLength > BACKLOG) return
  const header = Buffer.alloc(5)
  header.writeUInt8(type, 0)
  header.writeUInt32BE(payload.length, 1)
  stdout.write(Buffer.concat([header, payload]))
}
