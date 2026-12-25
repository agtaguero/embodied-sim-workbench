"""The CPU recipe is supplied by the site, never by a submitted command."""

from contracts.api import CreateRun, Requirements
from contracts.execution import Channel, Layout, Participant, RunConfig, WorkItem


def inspection(site, source):
    recipe = site.recipe
    if recipe is None:
        raise ValueError("CPU inspection not configured")
    channel = Channel(name="byte", unit="byte", frame="file", mode="absolute", meaning="file byte")
    role = Participant(
        role="data",
        image_sha256=site.inputs.images["data"].split("@sha256:")[1],
        launch_spec=recipe,
    )
    work = WorkItem(
        work_id="inspect", seed=0, instruction="byte histogram", initial_condition=source
    )
    return CreateRun(
        config=RunConfig(
            schema_version="execution/1",
            task=recipe,
            environment=recipe,
            protocol=recipe,
            participants=(role,),
            policy=None,
            action_source="script",
            work=(work,),
            layout=Layout(robot="file", fps=1, cameras=(), state=(channel,), actions=(channel,)),
        ),
        requirements=Requirements(cpu_millis=1000, memory_bytes=1024**3, gpus=0),
        sources=(source,),
    )
