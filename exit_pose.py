"""Where a robot should park after drawing: a pose clear of the fresh ink, inside
its region, facing a marker it can see."""

from __future__ import annotations

import math

import numpy as np
from shapely.geometry import LineString
from shapely.geometry import Point as ShapelyPoint
from shapely.ops import unary_union

from .canvas import Marker, Region
from .commands import Pose


def compute_exit_pose(
    strokes,
    markers: list[Marker],
    allowed_region: Region,
    robot_radius: float = 80,
    min_marker_distance: float = 300,
    max_marker_distance: float = 700,
    distance_step: float = 5,
    boundary: float = 80,
    marker_weight: float = 1.0,
    center_weight: float = 1.0,
    drawing_weight: float = 2.0,
    debug_plot: bool = False,
) -> Pose:

    # Original drawing (used for distance scoring)
    drawing_lines = unary_union(
        [LineString(stroke) for stroke in strokes if len(stroke) >= 2]
    )

    # Buffered drawing (used for collision checking)
    drawing = drawing_lines.buffer(robot_radius)

    best_pose = None
    best_score = float("inf")

    robot = np.array(strokes[-1][-1])

    if allowed_region is not None:
        region_center = np.array(
            [
                allowed_region.x + allowed_region.width / 2,
                allowed_region.y + allowed_region.height / 2,
            ]
        )
    else:
        region_center = None

    for marker in markers:

        if marker.yaw is None:
            continue

        marker_pos = np.array([marker.x, marker.y])

        normal = np.array(
            [
                math.cos(marker.yaw),
                math.sin(marker.yaw),
            ]
        )

        for d in np.arange(
            min_marker_distance,
            max_marker_distance + distance_step,
            distance_step,
        ):

            candidate = marker_pos + d * normal
            point = ShapelyPoint(*candidate)

            # ----------------------------------------------------------
            # Must be inside region
            # ----------------------------------------------------------

            if allowed_region is not None:

                if not (
                    allowed_region.x
                    <= candidate[0]
                    <= allowed_region.x + allowed_region.width
                    and allowed_region.y
                    <= candidate[1]
                    <= allowed_region.y + allowed_region.height
                ):
                    continue

                distance_to_boundary = min(
                    candidate[0] - allowed_region.x,
                    allowed_region.x + allowed_region.width - candidate[0],
                    candidate[1] - allowed_region.y,
                    allowed_region.y + allowed_region.height - candidate[1],
                )

                if distance_to_boundary < boundary:
                    continue

            # ----------------------------------------------------------
            # Collision with buffered drawing
            # ----------------------------------------------------------

            if drawing.contains(point):
                continue

            # ----------------------------------------------------------
            # Distances for scoring
            # ----------------------------------------------------------

            marker_distance = np.linalg.norm(candidate - marker_pos)

            if region_center is not None:
                center_distance = np.linalg.norm(candidate - region_center)
            else:
                center_distance = 0

            # Distance to the actual drawing (not the buffered version)
            drawing_distance = drawing_lines.distance(point)

            score = (
                marker_weight * marker_distance
                + center_weight * center_distance
                + drawing_weight * drawing_distance
            )

            if score < best_score:

                heading = math.atan2(
                    marker.y - candidate[1],
                    marker.x - candidate[0],
                )

                best_score = score

                best_pose = Pose(
                    x=float(candidate[0]),
                    y=float(candidate[1]),
                    headingDegrees=math.degrees(heading),
                )
    if best_pose is not None:
        return best_pose

    print(
        f"Unable to compute best pose for region: {allowed_region.id}, robot: {allowed_region.robot}. Computing default."
    )

    # ------------------------------------------------------------------
    # Fallback: no candidate survived the region / collision / scoring
    # filters (e.g. the drawing fills the region, or no marker had a
    # usable yaw). Default to the center of the allowed region, facing
    # the nearest marker — mirroring the primary loop's heading, which
    # always points from the pose back toward a marker.
    # ------------------------------------------------------------------
    fallback_center = region_center if region_center is not None else robot

    heading_degrees = 0.0
    if markers:
        nearest = min(
            markers,
            key=lambda m: (m.x - fallback_center[0]) ** 2
            + (m.y - fallback_center[1]) ** 2,
        )
        heading_degrees = math.degrees(
            math.atan2(
                nearest.y - fallback_center[1],
                nearest.x - fallback_center[0],
            )
        )

    return Pose(
        x=float(fallback_center[0]),
        y=float(fallback_center[1]),
        headingDegrees=heading_degrees,
    )
