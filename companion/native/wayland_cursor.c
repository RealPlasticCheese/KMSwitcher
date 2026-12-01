/* Read cursor metadata from a portal-authorized PipeWire stream.
 * Video pixels are never inspected, copied, written or transmitted. */
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>
#include <spa/buffer/meta.h>

struct cursor_reader {
    struct pw_main_loop *loop;
    struct pw_stream *stream;
    struct spa_hook listener;
    struct spa_video_info_raw format;
};

static void stop(void *data, int signal_number)
{
    (void)signal_number;
    pw_main_loop_quit(((struct cursor_reader *)data)->loop);
}

static void process(void *data)
{
    struct cursor_reader *reader = data;
    struct pw_buffer *buffer;
    while ((buffer = pw_stream_dequeue_buffer(reader->stream))) {
        const struct spa_meta_cursor *cursor = spa_buffer_find_meta_data(
            buffer->buffer, SPA_META_Cursor, sizeof(struct spa_meta_cursor));
        const struct spa_meta_header *header = spa_buffer_find_meta_data(
            buffer->buffer, SPA_META_Header, sizeof(struct spa_meta_header));
        if (cursor && reader->format.size.width && reader->format.size.height) {
            /* Normalized stream coordinates also handle fractional desktop scaling. */
            if (header && !(header->flags & SPA_META_HEADER_FLAG_CORRUPTED) && header->pts >= 0
                && spa_meta_cursor_is_valid(cursor) && cursor->position.x >= 0 && cursor->position.y >= 0)
                printf("{\"x\":%.9f,\"y\":%.9f,\"time\":%.9f}\n",
                    (double)cursor->position.x / reader->format.size.width,
                    (double)cursor->position.y / reader->format.size.height, (double)header->pts / 1000000000.0);
            else
                puts("{\"hidden\":true}");
            fflush(stdout);
        }
        pw_stream_queue_buffer(reader->stream, buffer);
    }
}

static void format_changed(void *data, uint32_t id, const struct spa_pod *param)
{
    struct cursor_reader *reader = data;
    if (id != SPA_PARAM_Format || !param || spa_format_video_raw_parse(param, &reader->format) < 0)
        return;
    uint8_t storage[512];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    const struct spa_pod *meta[2];
    meta[0] = spa_pod_builder_add_object(&builder,
        SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
        SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Cursor),
        SPA_PARAM_META_size, SPA_POD_Int(sizeof(struct spa_meta_cursor) +
            sizeof(struct spa_meta_bitmap) + 256 * 256 * 4));
    meta[1] = spa_pod_builder_add_object(&builder,
        SPA_TYPE_OBJECT_ParamMeta, SPA_PARAM_Meta,
        SPA_PARAM_META_type, SPA_POD_Id(SPA_META_Header),
        SPA_PARAM_META_size, SPA_POD_Int(sizeof(struct spa_meta_header)));
    pw_stream_update_params(reader->stream, meta, 2);
}

static void state_changed(void *data, enum pw_stream_state old,
                          enum pw_stream_state state, const char *error)
{
    (void)old;
    if (state == PW_STREAM_STATE_STREAMING) {
        puts("{\"stream\":true}");
        fflush(stdout);
    }
    if (state == PW_STREAM_STATE_ERROR) {
        fprintf(stderr, "PipeWire cursor stream failed: %s\n", error ? error : "unknown error");
        pw_main_loop_quit(((struct cursor_reader *)data)->loop);
    }
}

static const struct pw_stream_events events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = state_changed,
    .param_changed = format_changed,
    .process = process,
};

int main(int argc, char **argv)
{
    if (argc != 3) { fputs("Usage: kms-wayland-cursor PIPEWIRE_FD NODE_ID_OR_serial:SERIAL\n", stderr); return 2; }
    char *end;
    errno = 0;
    long fd = strtol(argv[1], &end, 10);
    if (errno || *end || fd < 0 || fd > INT32_MAX) return 2;
    uint32_t target_id = PW_ID_ANY;
    const char *serial = strncmp(argv[2], "serial:", 7) == 0 ? argv[2] + 7 : NULL;
    if (!serial) {
        errno = 0;
        unsigned long node = strtoul(argv[2], &end, 10);
        if (errno || !*argv[2] || *end || node >= UINT32_MAX) return 2;
        target_id = (uint32_t)node;
    }
    pw_init(&argc, &argv);
    struct cursor_reader reader = {0};
    reader.loop = pw_main_loop_new(NULL);
    if (!reader.loop) return 1;
    struct pw_context *context = pw_context_new(pw_main_loop_get_loop(reader.loop), NULL, 0);
    struct pw_core *core = context ? pw_context_connect_fd(context, (int)fd, NULL, 0) : NULL;
    if (!core) return 1;
    struct pw_properties *properties = pw_properties_new(
        PW_KEY_MEDIA_TYPE, "Video", PW_KEY_MEDIA_CATEGORY, "Capture", PW_KEY_MEDIA_ROLE, "Screen", NULL);
    if (serial) pw_properties_set(properties, PW_KEY_TARGET_OBJECT, serial);
    reader.stream = pw_stream_new(core, "KMSwitcher cursor verification", properties);
    if (!reader.stream) return 1;
    pw_stream_add_listener(reader.stream, &reader.listener, &events, &reader);
    uint8_t storage[1024];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    const struct spa_pod *format = spa_pod_builder_add_object(&builder,
        SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat,
        SPA_FORMAT_mediaType, SPA_POD_Id(SPA_MEDIA_TYPE_video),
        SPA_FORMAT_mediaSubtype, SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
        SPA_FORMAT_VIDEO_format, SPA_POD_CHOICE_ENUM_Id(5, SPA_VIDEO_FORMAT_BGRx,
            SPA_VIDEO_FORMAT_BGRx, SPA_VIDEO_FORMAT_BGRA, SPA_VIDEO_FORMAT_RGBx, SPA_VIDEO_FORMAT_RGBA),
        SPA_FORMAT_VIDEO_size, SPA_POD_CHOICE_RANGE_Rectangle(
            &SPA_RECTANGLE(1920, 1080), &SPA_RECTANGLE(1, 1), &SPA_RECTANGLE(32768, 32768)),
        SPA_FORMAT_VIDEO_framerate, SPA_POD_CHOICE_RANGE_Fraction(
            &SPA_FRACTION(30, 1), &SPA_FRACTION(0, 1), &SPA_FRACTION(60, 1)));
    pw_loop_add_signal(pw_main_loop_get_loop(reader.loop), SIGTERM, stop, &reader);
    pw_loop_add_signal(pw_main_loop_get_loop(reader.loop), SIGINT, stop, &reader);
    int result = pw_stream_connect(reader.stream, PW_DIRECTION_INPUT, target_id,
        PW_STREAM_FLAG_AUTOCONNECT | PW_STREAM_FLAG_MAP_BUFFERS, &format, 1);
    if (result >= 0) result = pw_main_loop_run(reader.loop);
    pw_stream_destroy(reader.stream);
    pw_core_disconnect(core);
    pw_context_destroy(context);
    pw_main_loop_destroy(reader.loop);
    pw_deinit();
    return result < 0 ? 1 : 0;
}
