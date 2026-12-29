"""The CPU recipe is supplied by the site, never by a submitted command."""

from contracts.api import CreateRun, Requirements
from contracts.execution import Channel, Layout, Participant, RunConfig, WorkItem


def cpu_request(site, work, layout, sources, cpu, memory_gib):
    recipe = site.recipe
    if recipe is None:
        raise ValueError("CPU inspection not configured")
    role = Participant(
        role="data",
        image_sha256=site.inputs.images["data"].split("@sha256:")[1],
        launch_spec=recipe,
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
            layout=layout,
        ),
        requirements=Requirements(cpu_millis=cpu * 1000, memory_bytes=memory_gib * 1024**3, gpus=0),
        sources=sources,
    )


def inspection(site, source):
    channel = Channel(name="byte", unit="byte", frame="file", mode="absolute", meaning="file byte")
    work = WorkItem(
        work_id="inspect", seed=0, instruction="byte histogram", initial_condition=source
    )
    layout = Layout(robot="file", fps=1, cameras=(), state=(channel,), actions=(channel,))
    return cpu_request(site, work, layout, (source,), 1, 1)


def dataset_request(site, plan):
    item = WorkItem(
        work_id=plan.operation, seed=0, instruction=plan.digest(), initial_condition=site.recipe
    )
    return cpu_request(site, item, plan.episodes[0].layout, plan.sources(), 2, 8)


def valid_cpu(site, request, plan):
    if not site.recipe or request.requirements.gpus or not request.sources:
        return False
    if plan:
        return dataset_request(site, plan) == request
    return len(request.sources) == 1 and request == inspection(site, request.sources[0])
