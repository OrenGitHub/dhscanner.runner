'''
Moving a job from one stage to the next : its status, and for a stage
served by the work queue, one item per unit of work of the job.
'''

from common.language import Language
from storage.interface import Storage
from coordinator.interface import Coordinator, Status
from workqueue.interface import Item, Stage, WorkQueue
from storage.models import CallablesMetadata, DhscannerAstMetadata

async def to_codegen(job_id: str, storage: Storage, coordinator: Coordinator, queue: WorkQueue) -> None:
    coordinator.set_status(job_id, Status.WaitingForCodegen)
    asts = await storage.load_dhscanner_asts_metadata_from_db(job_id)
    if not asts:
        await to_kbgen(job_id, storage, coordinator, queue)
        return
    await queue.put(Stage.Codegen, job_id, [
        {
            'dhscanner_ast_unique_id': a.dhscanner_ast_unique_id,
            'original_filename': a.original_filename,
            'language': a.language.value
        }
        for a in asts
    ])

def codegen_item(item: Item) -> DhscannerAstMetadata:
    return DhscannerAstMetadata(
        dhscanner_ast_unique_id=item.fields['dhscanner_ast_unique_id'],
        job_id=item.job_id,
        original_filename=item.fields['original_filename'],
        language=Language(item.fields['language'])
    )

async def to_kbgen(job_id: str, storage: Storage, coordinator: Coordinator, queue: WorkQueue) -> None:
    coordinator.set_status(job_id, Status.WaitingForKbgen)
    cs = await storage.load_callables_metadata_from_db(job_id)
    items = [
        {
            'callable_unique_id': c.callable_unique_id,
            'num_callables': str(c.num_callables),
            'i': str(i),
            'original_filename': c.original_filename,
            'language': c.language.value
        }
        for c in cs for i in range(c.num_callables)
    ]
    if not items:
        to_queryengine(job_id, coordinator)
        return
    await queue.put(Stage.Kbgen, job_id, items)

def kbgen_item(item: Item) -> tuple[CallablesMetadata, int]:
    c = CallablesMetadata(
        callable_unique_id=item.fields['callable_unique_id'],
        num_callables=int(item.fields['num_callables']),
        job_id=item.job_id,
        original_filename=item.fields['original_filename'],
        language=Language(item.fields['language'])
    )
    return c, int(item.fields['i'])

def to_queryengine(job_id: str, coordinator: Coordinator) -> None:
    coordinator.set_status(job_id, Status.WaitingForQueryengine)
