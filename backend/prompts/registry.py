"""管理 Phoenix 提示词版本与发布。运行 python -m backend.prompts.registry --help 查看子命令。"""

import argparse
import json
import os
from urllib.parse import urlsplit

from backend.config import settings
from backend.prompts.phoenix import PhoenixPromptSupplier
from backend.prompts.loader import CATALOG, published
from backend.prompts.contracts import PromptError


def model_metadata(model: str, endpoint: str, provider: str | None = None) -> dict:
    if not isinstance(model, str) or not model.strip():
        raise ValueError('未明确配置模型，请先设置 INTERVIEW_WORKBENCH_OPENAI_MODEL。')
    provider = provider or {'api.deepseek.com': 'DEEPSEEK', 'api.openai.com': 'OPENAI'}.get(urlsplit(endpoint).hostname)
    if provider not in {'OPENAI', 'DEEPSEEK'}:
        raise ValueError('无法确定 Phoenix 模型提供商，请确认提供商与端点配置。')
    return {'model_name': model.strip(), 'model_provider': provider}


def bootstrap(supplier: PhoenixPromptSupplier, *, provider: str | None = None) -> list[dict]:
    """Deployment owns first-install seeding; never open the application database."""
    model = settings.openai_model
    names = list(json.loads(CATALOG.read_text()))
    metadata = model_metadata(model, settings.openai_base_url, provider)
    results = initialize(supplier, names, publish=True, model=metadata)
    validate_releases(supplier, names)
    return results


def validate_releases(supplier: PhoenixPromptSupplier, names: list[str]) -> None:
    """Read production contracts without creating versions or moving tags."""
    from backend.prompts.loader import validate_contract

    for name in names:
        try:
            validate_contract(supplier.fetch(name, tag='production'), published(name))
        except PromptError as exc:
            raise PromptError(name + ':' + exc.category) from None


def registry_model() -> dict:
    """Match startup's persisted model settings; never assume the Settings default."""
    from backend.db import SessionLocal
    from backend.models import AppSetting

    model = settings.openai_model if 'openai_model' in settings.model_fields_set else ''
    endpoint = settings.openai_base_url
    with SessionLocal() as db:
        stored = db.get(AppSetting, 'openai_model')
        if stored is not None:
            model = stored.value.get('value', '')
        stored = db.get(AppSetting, 'openai_base_url')
        if stored is not None:
            endpoint = stored.value.get('value', '')
    return model_metadata(model, endpoint)


def initialize(supplier: PhoenixPromptSupplier, names: list[str], publish: bool = False,
               *, model: dict | None = None) -> list[dict]:
    """按名称初始化提示词，只有显式传入 publish=True 时才执行发布。"""
    results = []
    for name in names:
        prompt = published(name)
        try:
            existing = supplier.request('GET', '/prompts/' + name + '/versions', params={'limit': 1})
            if not existing['data']:
                raise PromptError('not_found')
        except PromptError as exc:
            if exc.category != 'not_found':
                raise
            created = supplier.request('POST', '/prompts', json={
                'prompt': {'name': name}, 'version': supplier.version_payload(prompt, **(model or registry_model()))})
            version = created['data']['id']
            if publish:
                supplier.request('POST', '/prompt_versions/' + version + '/tags', json={'name': 'production'})
            results.append({'name': name, 'action': 'created', 'version': version, 'published': publish})
        else:
            results.append({'name': name, 'action': 'unchanged'})
    return results


def sync_model(supplier: PhoenixPromptSupplier, names: list[str], model: dict) -> list[dict]:
    """Explicitly release new versions while preserving the current production payload."""
    from backend.prompts.loader import validate_contract

    results = []
    for name in names:
        current = supplier.request('GET', '/prompts/' + name + '/tags/production')['data']
        validate_contract(supplier.fetch(name, tag='production', version=current['id']), published(name))
        if all(current[key] == value for key, value in model.items()):
            results.append({'name': name, 'action': 'unchanged'})
            continue
        payload = {key: value for key, value in current.items() if key not in {'id', 'created_at'}}
        payload.update(model)
        provider = model['model_provider'].lower()
        old_parameters = current['invocation_parameters']
        payload['invocation_parameters'] = {
            'type': provider, provider: old_parameters[old_parameters['type']]}
        created = supplier.request('POST', '/prompts/' + name + '/versions', json={'version': payload})
        version = created['data']['id']
        supplier.request('POST', '/prompt_versions/' + version + '/tags', json={'name': 'production'})
        results.append({'name': name, 'action': 'published', 'previous_version': current['id'], 'version': version})
    return results


def main():
    parser = argparse.ArgumentParser(description='Explicit Phoenix prompt initialization; existing prompts are never overwritten.')
    parser.add_argument('operation', choices=['check', 'bootstrap', 'initialize', 'publish', 'export', 'sync-model'])
    parser.add_argument('--name', choices=list(json.loads(CATALOG.read_text())))
    parser.add_argument('--version')
    parser.add_argument('--model-provider', choices=['OPENAI', 'DEEPSEEK'], help='Explicit provider metadata for bootstrap with a custom endpoint')
    parser.add_argument('--publish-new', action='store_true', help='Publish only prompts newly created by initialization')
    parser.add_argument('--output', help='Export one released template snapshot outside Git')
    args = parser.parse_args()
    supplier = PhoenixPromptSupplier(settings.phoenix_registry_url, settings.phoenix_registry_key, settings.prompt_timeout)
    if args.model_provider and args.operation != 'bootstrap':
        parser.error('--model-provider is only supported with bootstrap')
    if args.operation == 'check':
        if args.name or args.version or args.publish_new or args.output:
            parser.error('check validates the complete published catalog')
        try:
            validate_releases(supplier, list(json.loads(CATALOG.read_text())))
        except PromptError as exc:
            if exc.category.endswith(':not_found'):
                raise SystemExit(3) from None
            parser.error(str(exc))
        return
    if args.operation == 'bootstrap':
        if args.name or args.version:
            parser.error('bootstrap validates the complete published catalog')
        try:
            result = bootstrap(supplier, provider=args.model_provider or os.getenv('INTERVIEW_WORKBENCH_PROMPT_MODEL_PROVIDER') or None)
        except (ValueError, PromptError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, ensure_ascii=False))
    elif args.operation == 'sync-model':
        try:
            model = registry_model()
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(sync_model(supplier, [args.name] if args.name else list(json.loads(CATALOG.read_text())),
                                    model), ensure_ascii=False))
    elif args.operation == 'initialize':
        print(json.dumps(initialize(supplier, [args.name] if args.name else list(json.loads(CATALOG.read_text())),
                                    args.publish_new), ensure_ascii=False))
    elif args.operation == 'publish':
        if not args.name or not args.version:
            parser.error('publish requires --name and --version')
        from backend.prompts.loader import validate_contract
        validate_contract(supplier.fetch(args.name, tag='production', version=args.version), published(args.name))
        supplier.request('POST', '/prompt_versions/' + args.version + '/tags', json={'name': 'production'})
        print('Published ' + args.name + ' ' + args.version)
    else:
        if not args.name or not args.output:
            parser.error('export requires --name and --output')
        from pathlib import Path
        prompt = supplier.fetch(args.name, tag='production', version=args.version)
        from backend.prompts.loader import validate_contract
        validate_contract(prompt, published(args.name))
        Path(args.output).write_text(prompt.model_dump_json(indent=2) + '\n')


if __name__ == '__main__':
    main()
