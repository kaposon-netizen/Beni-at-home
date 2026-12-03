// Test-only data; TEST-NET IPs and dummy authentication strings, never devices.
export const SDP=[
  'v=0','o=- 1 1 IN IP4 127.0.0.1','s=-','t=0 0','a=group:BUNDLE audio video data',
  'a=ice-ufrag:test-only','a=ice-pwd:not-a-real-credential',
  'a=fingerprint:sha-256 AA:BB:CC:DD','a=setup:actpass',
  'm=audio 9 UDP/TLS/RTP/SAVPF 111','c=IN IP4 0.0.0.0','b=TIAS:64000',
  'a=mid:audio','a=recvonly','a=rtpmap:111 opus/48000/2',
  'm=video 9 UDP/TLS/RTP/SAVPF 104 105 106','c=IN IP4 0.0.0.0',
  'a=mid:video','a=recvonly','a=rtpmap:104 H265/90000',
  'a=fmtp:104 profile-id=1;tier-flag=0;level-id=93',
  'a=rtpmap:105 H265/90000','a=fmtp:105 profile-id=2;level-id=93',
  'a=rtpmap:106 rtx/90000','a=fmtp:106 apt=104',
  'a=rtcp-fb:104 nack','a=rtcp-fb:104 nack pli',
  'a=candidate:1 1 UDP 12345 192.0.2.1 50000 typ host',
  'm=application 9 UDP/DTLS/SCTP webrtc-datachannel','c=IN IP4 0.0.0.0',
  'a=mid:data','a=sctp-port:5000','a=max-message-size:65536','',
].join('\r\n');
