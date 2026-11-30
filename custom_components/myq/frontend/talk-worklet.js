// @ts-nocheck -- Runs in the audio worklet scope, whose globals the DOM types lack.
/**
 * Turns microphone audio into 16 kHz 16-bit mono PCM for a TC camera, posted in 20 ms pieces (the
 * camera's frame length), so no sound waits in the browser for a longer piece to fill.
 */

const RATE = 16000;
const PIECE = 320;

class MyQTalkProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    // sampleRate is the audio context's own rate, usually 44.1 or 48 kHz.
    this.step = sampleRate / RATE;
    this.position = 0;
    this.sum = 0;
    this.count = 0;
    this.piece = new Int16Array(PIECE);
    this.filled = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (let index = 0; index < channel.length; index++) {
      // Each output sample is the mean of the input samples it covers: a plain low-pass
      // filter, enough for speech.
      this.sum += channel[index];
      this.count++;
      this.position++;
      if (this.position < this.step) continue;
      this.position -= this.step;
      const value = Math.max(-1, Math.min(1, this.sum / this.count));
      this.sum = 0;
      this.count = 0;
      this.piece[this.filled++] = value < 0 ? value * 0x8000 : value * 0x7fff;
      if (this.filled === PIECE) {
        this.port.postMessage(this.piece, [this.piece.buffer]);
        this.piece = new Int16Array(PIECE);
        this.filled = 0;
      }
    }
    return true;
  }
}

registerProcessor("myq-talk", MyQTalkProcessor);
