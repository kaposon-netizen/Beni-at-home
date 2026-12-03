// Read one grayscale frame on stdin and report AprilTag corners and optional range.
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include "apriltag.h"
#include "apriltag_pose.h"
#include "common/image_u8.h"
#include "tagStandard41h12.h"

#define TAG_SIZE_M 0.060

static double range_to_tag(apriltag_detection_t *tag, const image_u8_t *image, double focal) {
    apriltag_detection_info_t info = {
        .det = tag, .tagsize = TAG_SIZE_M, .fx = focal, .fy = focal,
        .cx = image->width / 2.0, .cy = image->height / 2.0,
    };
    apriltag_pose_t pose;
    estimate_tag_pose(&info, &pose);

    const double x = MATD_EL(pose.t, 0, 0);
    const double y = MATD_EL(pose.t, 1, 0);
    const double z = MATD_EL(pose.t, 2, 0);
    const double q = TAG_SIZE_M / 2;
    const double points[4][2] = {{-q, q}, {q, q}, {q, -q}, {-q, -q}};
    double max_error = 0;
    for (int i = 0; i < 4; i++) {
        double u = points[i][0], v = points[i][1];
        double depth = MATD_EL(pose.R, 2, 0)*u + MATD_EL(pose.R, 2, 1)*v + z;
        double camera_x = MATD_EL(pose.R, 0, 0)*u + MATD_EL(pose.R, 0, 1)*v + x;
        double camera_y = MATD_EL(pose.R, 1, 0)*u + MATD_EL(pose.R, 1, 1)*v + y;
        double error = hypot(info.fx*camera_x/depth + info.cx - tag->p[i][0],
                             info.fy*camera_y/depth + info.cy - tag->p[i][1]);
        if (!(depth > 0) || !isfinite(error)) {
            max_error = INFINITY;
            break;
        }
        max_error = fmax(max_error, error);
    }
    matd_destroy(pose.R);
    matd_destroy(pose.t);
    return z > 0 && max_error <= 2 ? hypot(hypot(x, y), z) : NAN;
}

int main(int argc, char **argv) {
    if (argc != 1 && argc != 4) return 2;
    image_u8_t *image = image_u8_create_from_pnm("/dev/stdin");
    if (!image) return 2;
    const double focal = argc == 4 && atoi(argv[1]) == image->width && atoi(argv[2]) == image->height
                         ? atof(argv[3]) : 0;
    apriltag_family_t *family = tagStandard41h12_create();
    apriltag_detector_t *detector = apriltag_detector_create();
    detector->quad_decimate = 1;  // Preserve pixels of distant tags.
    apriltag_detector_add_family_bits(detector, family, 0);

    printf("{\"width\":%d,\"height\":%d,\"tags\":[", image->width, image->height);
    zarray_t *detections = apriltag_detector_detect(detector, image);
    for (int i = 0; i < zarray_size(detections); i++) {
        apriltag_detection_t *tag;
        zarray_get(detections, i, &tag);
        double range = focal > 0 && tag->decision_margin >= 30 ? range_to_tag(tag, image, focal) : NAN;
        printf("%s{\"id\":%d,\"margin\":%.3f,\"corners\":[", i ? "," : "", tag->id, tag->decision_margin);
        for (int j = 0; j < 4; j++) {
            printf("%s[%.3f,%.3f]", j ? "," : "", tag->p[j][0], tag->p[j][1]);
        }
        printf("],\"distance_m\":");
        if (isfinite(range)) printf("%.6f", range);
        else printf("null");
        printf("}");
    }
    printf("]}\n");

    apriltag_detections_destroy(detections);
    apriltag_detector_destroy(detector);
    tagStandard41h12_destroy(family);
    image_u8_destroy(image);
    return 0;
}
