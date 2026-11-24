import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import onnx
from onnx import TensorProto, helper

import convert_cli
import web.app as web_app
from converter.yolo.mud import write_maixcam2_yolo_mud
from converter.yolo.node_profiles import get_yolo_profile


def _constant_node(index: int, name: str, shape: tuple) -> onnx.NodeProto:
    count = 1
    for dim in shape:
        count *= dim
    tensor = helper.make_tensor(f"const_{index}", TensorProto.FLOAT, list(shape), [0.0] * count)
    return helper.make_node("Constant", [], [name], name=f"const_node_{index}", value=tensor)


def make_onnx(path: Path, tensors: list[tuple[str, tuple]], output_name: str, metadata: dict | None = None) -> None:
    """Create a tiny ONNX graph whose tensor names/shapes mirror an Ultralytics export."""
    nodes = [_constant_node(index, name, shape) for index, (name, shape) in enumerate(tensors)]
    graph = helper.make_graph(
        nodes,
        "synthetic",
        [helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 8, 8])],
        [helper.make_tensor_value_info(output_name, TensorProto.FLOAT, None)],
    )
    model = helper.make_model(graph)
    if metadata:
        for key, value in metadata.items():
            item = model.metadata_props.add()
            item.key, item.value = key, value
    onnx.save(model, str(path))


# Shapes match a real Ultralytics 8.4 export at 640x480 (anchors 6300), only trimmed for file size.
OBB_LIKE = [
    ("/model.0/conv/Conv_output_0", (1, 32, 16, 16)),
    ("/model.23/dfl/conv/Conv_output_0", (1, 1, 4, 63)),
    ("/model.23/Sigmoid_1_output_0", (1, 15, 63)),
    ("/model.23/Sigmoid_output_0", (1, 1, 63)),
]

SEG_LIKE = [
    ("/model.23/dfl/conv/Conv_output_0", (1, 1, 4, 63)),
    ("/model.23/Sigmoid_output_0", (1, 80, 63)),
    ("/model.23/Concat_2_output_0", (1, 32, 63)),
    ("output1", (1, 32, 4, 4)),
]


class FakeNode:
    def __init__(self, op_type: str, outputs: list[str]) -> None:
        self.op_type = op_type
        self.output = outputs


class FakeGraph:
    def __init__(self, nodes: list[FakeNode], outputs: list[str]) -> None:
        self.node = nodes
        self.output = [type("Value", (), {"name": name})() for name in outputs]


class FakeModel:
    def __init__(self, graph: FakeGraph) -> None:
        self.graph = graph


class TaskDetectionTests(unittest.TestCase):
    def test_read_model_task_from_onnx_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cases = {"segment": "seg", "obb": "obb", "detect": "detect", "pose": "pose"}
            for raw, expected in cases.items():
                path = Path(tmp) / f"{raw}.onnx"
                make_onnx(path, SEG_LIKE, "output1", metadata={"task": raw})
                self.assertEqual(convert_cli.read_model_task(path), expected)

    def test_read_model_task_returns_none_without_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plain.onnx"
            make_onnx(path, SEG_LIKE, "output1")
            self.assertIsNone(convert_cli.read_model_task(path))
            self.assertIsNone(convert_cli.read_model_task(Path("model.pt")))

    def test_task_mismatch_is_rejected_before_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seg.onnx"
            make_onnx(path, SEG_LIKE, "output1", metadata={"task": "segment"})
            with self.assertRaises(ValueError) as raised:
                convert_cli.ensure_task_matches(path, get_yolo_profile("yolo11", "detect"))
            message = str(raised.exception)
            self.assertIn("Seg", message)
            self.assertIn("--task seg", message)

    def test_task_match_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seg.onnx"
            make_onnx(path, SEG_LIKE, "output1", metadata={"task": "segment"})
            convert_cli.ensure_task_matches(path, get_yolo_profile("yolo11", "seg"))

    def test_missing_metadata_warns_instead_of_failing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seg.onnx"
            make_onnx(path, SEG_LIKE, "output1")
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                convert_cli.ensure_task_matches(path, get_yolo_profile("yolo11", "detect"))
            self.assertIn("WARNING", buffer.getvalue())


class OutputNodeValidationTests(unittest.TestCase):
    def test_matching_profile_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seg.onnx"
            make_onnx(path, SEG_LIKE, "output1", metadata={"task": "segment"})
            convert_cli.validate_output_nodes(path, get_yolo_profile("yolo11", "seg"))

    def test_missing_node_lists_head_tensors_with_shapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "obb.onnx"
            make_onnx(path, OBB_LIKE, "output0", metadata={"task": "obb"})
            with self.assertRaises(ValueError) as raised:
                convert_cli.validate_output_nodes(path, get_yolo_profile("yolo11", "seg"))
            message = str(raised.exception)
            self.assertIn("output1", message)
            self.assertIn("/model.23/Sigmoid_1_output_0", message)
            self.assertIn("(1, 15, 63)", message)
            # head tensors must be listed before backbone tensors, otherwise the hint is useless
            self.assertLess(message.index("/model.23/"), message.index("/model.0/"))

    def test_candidate_tensors_prefers_graph_outputs_and_head_ops(self) -> None:
        nodes = [
            FakeNode("Constant", ["/model.0/conv/Conv_output_0"]),
            FakeNode("Conv", ["/model.23/dfl/conv/Conv_output_0"]),
            FakeNode("Mul", ["/model.23/Sub_output_0"]),
            FakeNode("Sigmoid", ["/model.23/Sigmoid_output_0"]),
        ]
        shapes = {
            "/model.0/conv/Conv_output_0": (1, 32, 16, 16),
            "/model.23/dfl/conv/Conv_output_0": (1, 1, 4, 63),
            "/model.23/Sub_output_0": (1, 2, 63),
            "/model.23/Sigmoid_output_0": (1, 80, 63),
            "output0": (1, 20, 63),
        }
        candidates = [name for name, _ in convert_cli.candidate_tensors(FakeModel(FakeGraph(nodes, ["output0"])), shapes)]
        self.assertEqual(
            candidates,
            [
                "output0",
                "/model.23/Sigmoid_output_0",
                "/model.23/dfl/conv/Conv_output_0",
                "/model.23/Sub_output_0",
                "/model.0/conv/Conv_output_0",
            ],
        )


class MudAndSummaryTests(unittest.TestCase):
    def test_mud_type_follows_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.mud"
            write_maixcam2_yolo_mud(
                path, model_name="m", model_type="yolo11", labels=["a"], model_task="seg"
            )
            text = path.read_text(encoding="utf-8")
            self.assertIn("type=seg", text)
            self.assertNotIn("type=detector", text)

    def test_job_summary_exposes_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            job_dir = Path(tmp) / "20260101_000000_m_maixcam2_yolo11"
            job_dir.mkdir()
            (job_dir / "job.json").write_text(
                json.dumps(
                    {
                        "status": "success",
                        "job_id": job_dir.name,
                        "model_name": "m",
                        "target": "maixcam2",
                        "yolo_version": "yolo11",
                        "task": "obb",
                    }
                ),
                encoding="utf-8",
            )
            summary = web_app.read_job_summary(job_dir)
            self.assertEqual(summary["task"], "obb")


if __name__ == "__main__":
    unittest.main()
