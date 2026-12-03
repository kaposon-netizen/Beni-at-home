import {stereoSEI} from './stereo-sei.js';

self.onrtctransform = ({transformer}) => {
  let missing = 0;
  transformer.readable.pipeThrough(new TransformStream({
    transform(frame, output) {
      const timing = stereoSEI(frame.data);
      const rtp = frame.getMetadata().rtpTimestamp ?? frame.timestamp;
      if (timing && Number.isInteger(rtp)) self.postMessage({rtp, timing});
      else if (++missing === 1 || missing % 30 === 0) self.postMessage({missing});
      output.enqueue(frame);
    }
  })).pipeTo(transformer.writable).catch(() => self.postMessage({ended:true}));
};
