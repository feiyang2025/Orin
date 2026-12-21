#include "system/loggerd/encoder/ffmpeg_encoder.h"

#include <fcntl.h>
#include <unistd.h>

#include <cassert>
#include <cstdio>
#include <cstdlib>

#define __STDC_CONSTANT_MACROS

extern "C" {
#include <libavcodec/avcodec.h>
#include <libavformat/avformat.h>
#include <libavutil/dict.h>
#include <libavutil/error.h>
#include <libavutil/imgutils.h>
}

#include "common/swaglog.h"
#include "common/util.h"
#include "common/yuv.h"

const int env_debug_encoder = (getenv("DEBUG_ENCODER") != NULL) ? atoi(getenv("DEBUG_ENCODER")) : 0;

FfmpegEncoder::FfmpegEncoder(const EncoderInfo &encoder_info, int in_width, int in_height)
    : VideoEncoder(encoder_info, in_width, in_height) {
  frame = av_frame_alloc();
  assert(frame);
  frame->format = AV_PIX_FMT_YUV420P;
  frame->width = out_width;
  frame->height = out_height;
  frame->linesize[0] = out_width;
  frame->linesize[1] = out_width/2;
  frame->linesize[2] = out_width/2;

  convert_buf.resize(in_width * in_height * 3 / 2);

  if (in_width != out_width || in_height != out_height) {
    downscale_buf.resize(out_width * out_height * 3 / 2);
  }
}

FfmpegEncoder::~FfmpegEncoder() {
  encoder_close();
  av_frame_free(&frame);
}

void FfmpegEncoder::encoder_open() {
  current_bitrate = pending_bitrate = encoder_info.get_settings(in_width).bitrate;
  // the open has to happen outside the assert: NDEBUG builds compile the call away
  bool opened = open_codec();
  assert(opened);
  segment_num++;
  counter = 0;
}

bool FfmpegEncoder::open_codec() {
  const EncoderSettings settings = encoder_info.get_settings(in_width);
  auto codec_id = settings.encode_type == cereal::EncodeIndex::Type::QCAMERA_H264
                      ? AV_CODEC_ID_H264
                      : AV_CODEC_ID_FFVHUFF;
  const AVCodec *codec = avcodec_find_encoder(codec_id);
  assert(codec);

  this->codec_ctx = avcodec_alloc_context3(codec);
  assert(this->codec_ctx);
  this->codec_ctx->width = frame->width;
  this->codec_ctx->height = frame->height;
  this->codec_ctx->pix_fmt = AV_PIX_FMT_YUV420P;
  this->codec_ctx->time_base = (AVRational){ 1, encoder_info.fps };

  // Apply the requested encoder settings instead of libavcodec's defaults. The
  // default GOP (250 frames for libx264) is far longer than these live streams
  // expect: a viewer that joins mid-GOP waits that long for the next keyframe
  // and cannot decode a single frame until then. B-frames would add reordering
  // latency on top of that.
  this->codec_ctx->bit_rate = current_bitrate;
  this->codec_ctx->gop_size = settings.gop_size;
  this->codec_ctx->max_b_frames = settings.b_frames;

  AVDictionary *options = nullptr;
  if (codec_id == AV_CODEC_ID_H264) {
    // Live streaming: no lookahead/frame reordering and SPS/PPS in band (no
    // global header), so every keyframe is a self-contained entry point for a
    // decoder that joined the stream mid-GOP.
    av_dict_set(&options, "tune", "zerolatency", 0);
    av_dict_set(&options, "preset", "veryfast", 0);
    // WebRTC negotiates H.264 as constrained baseline (the answer SDP carries
    // profile-level-id 42e01f, the same as the hardware encoder on device).
    // This has to go through the AVCodecContext field: libx264's private "profile"
    // option takes a profile *name*, so handing it FF_PROFILE_H264_BASELINE makes
    // x264 fail with "invalid profile: 66" and avcodec_open2 returns EINVAL, which
    // takes the whole livestream down.
    this->codec_ctx->profile = FF_PROFILE_H264_BASELINE;
  }
  int err = avcodec_open2(this->codec_ctx, codec, &options);
  if (err < 0) {
    char errbuf[128] = {0};
    av_strerror(err, errbuf, sizeof(errbuf));
    LOGE("ffmpeg encoder open failed: %s (width=%d height=%d fps=%d gop=%d bitrate=%d)",
         errbuf, frame->width, frame->height, encoder_info.fps, settings.gop_size, current_bitrate);
    AVDictionaryEntry *entry = nullptr;
    while ((entry = av_dict_get(options, "", entry, AV_DICT_IGNORE_SUFFIX)) != nullptr) {
      LOGE("  unused encoder option %s=%s", entry->key, entry->value);
    }
  }
  av_dict_free(&options);
  if (err < 0) return false;

  is_open = true;
  return true;
}

void FfmpegEncoder::encoder_close() {
  if (!is_open) return;

  avcodec_free_context(&codec_ctx);
  is_open = false;
}

void FfmpegEncoder::set_bitrate(int bitrate) {
  // encoderd re-applies the livestream controls for every frame, so only a real
  // change is interesting. libx264 latches its rate control at avcodec_open2:
  // changing AVCodecContext::bit_rate mid-stream does nothing (measured with ffmpeg
  // 6.1: packet sizes are unchanged after a 10x request), so the new rate is applied
  // by reopening the codec on the next frame.
  if (bitrate == current_bitrate || bitrate == pending_bitrate) return;
  if (bitrate <= 0) {
    LOGE("invalid livestream encoder bitrate %d", bitrate);
    return;
  }
  pending_bitrate = bitrate;
}

void FfmpegEncoder::request_keyframe() {
  // The livestream consumer leaves the request up until it sees a keyframe, so this
  // only arms the next frame; libx264 honours a forced picture type.
  force_keyframe = true;
}

int FfmpegEncoder::encode_frame(VisionBuf* buf, VisionIpcBufExtra *extra) {
  assert(buf->width == this->in_width);
  assert(buf->height == this->in_height);

  if (!is_open) return -1;

  if (pending_bitrate != current_bitrate) {
    // A livestream bitrate change needs a fresh codec context. That is not a new
    // segment, so the packet bookkeeping keeps running; a fresh encoder also starts a
    // GOP, which is the entry point a viewer wants after a rate change anyway.
    int prev_segment = segment_num, prev_counter = counter, prev_bitrate = current_bitrate;
    encoder_close();
    current_bitrate = pending_bitrate;
    if (!open_codec()) {
      LOGE("ffmpeg encoder %s could not reopen at %d bps, staying at %d bps",
           encoder_info.publish_name, current_bitrate, prev_bitrate);
      current_bitrate = prev_bitrate;
      if (!open_codec()) return -1;
    }
    segment_num = prev_segment;
    counter = prev_counter;
    pending_bitrate = current_bitrate;
    LOGD("ffmpeg encoder %s bitrate -> %d", encoder_info.publish_name, current_bitrate);
  }

  uint8_t *cy = convert_buf.data();
  uint8_t *cu = cy + in_width * in_height;
  uint8_t *cv = cu + (in_width / 2) * (in_height / 2);
  yuv::nv12_to_i420(buf->y, buf->stride,
                    buf->uv, buf->stride,
                    cy, in_width,
                    cu, in_width/2,
                    cv, in_width/2,
                    in_width, in_height);

  if (downscale_buf.size() > 0) {
    uint8_t *out_y = downscale_buf.data();
    uint8_t *out_u = out_y + frame->width * frame->height;
    uint8_t *out_v = out_u + (frame->width / 2) * (frame->height / 2);
    yuv::i420_scale(cy, in_width,
                    cu, in_width/2,
                    cv, in_width/2,
                    in_width, in_height,
                    out_y, frame->width,
                    out_u, frame->width/2,
                    out_v, frame->width/2,
                    frame->width, frame->height);
    frame->data[0] = out_y;
    frame->data[1] = out_u;
    frame->data[2] = out_v;
  } else {
    frame->data[0] = cy;
    frame->data[1] = cu;
    frame->data[2] = cv;
  }
  frame->pict_type = force_keyframe ? AV_PICTURE_TYPE_I : AV_PICTURE_TYPE_NONE;
  force_keyframe = false;
  frame->pts = counter*50*1000; // 50ms per frame

  int ret = counter;

  int err = avcodec_send_frame(this->codec_ctx, frame);
  if (err < 0) {
    LOGE("avcodec_send_frame error %d", err);
    ret = -1;
  }

  AVPacket pkt = {};
  pkt.data = NULL;
  pkt.size = 0;
  while (ret >= 0) {
    err = avcodec_receive_packet(this->codec_ctx, &pkt);
    if (err == AVERROR_EOF) {
      break;
    } else if (err == AVERROR(EAGAIN)) {
      // Encoder might need a few frames on startup to get started. Keep going
      ret = 0;
      break;
    } else if (err < 0) {
      LOGE("avcodec_receive_packet error %d", err);
      ret = -1;
      break;
    }

    if (env_debug_encoder) {
      printf("%20s got %8d bytes flags %8x idx %4d id %8d\n", encoder_info.publish_name, pkt.size, pkt.flags, counter, extra->frame_id);
    }

    publisher_publish(segment_num, counter, *extra,
      (pkt.flags & AV_PKT_FLAG_KEY) ? V4L2_BUF_FLAG_KEYFRAME : 0,
      kj::arrayPtr<capnp::byte>(pkt.data, (size_t)0), // TODO: get the header
      kj::arrayPtr<capnp::byte>(pkt.data, pkt.size));

    counter++;
  }
  av_packet_unref(&pkt);
  return ret;
}
