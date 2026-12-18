"""Builds the adapters from the configuration."""

from collections.abc import Mapping
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.base import Adapter
from concord.adapters.crm import CrmAdapter
from concord.adapters.gateway import DEFAULT_LIMITS, Gateway, Limits
from concord.adapters.lists import ListsAdapter
from concord.adapters.wordpress import WordPressAdapter
from concord.models import System
from concord.settings import WorkerSettings


@dataclass(frozen=True)
class Adapters:
    crm: CrmAdapter
    lists: ListsAdapter
    wordpress: WordPressAdapter

    def by_system(self) -> dict[System, Adapter]:
        return {System.CRM: self.crm, System.LISTS: self.lists, System.WORDPRESS: self.wordpress}


def connect(
    settings: WorkerSettings,
    engine: AsyncEngine,
    http: httpx.AsyncClient,
    limits: Mapping[System, Limits] = DEFAULT_LIMITS,
) -> Adapters:
    def gateway(system: System) -> Gateway:
        return Gateway(system, engine, http, limits[system])

    return Adapters(
        crm=CrmAdapter(gateway(System.CRM), settings.crm_api_url, settings.crm_api_token),
        lists=ListsAdapter(
            gateway(System.LISTS),
            settings.lists_api_url,
            settings.lists_resource,
            settings.lists_api_token,
        ),
        wordpress=WordPressAdapter(
            gateway(System.WORDPRESS), settings.wordpress_api_url, settings.wordpress_shared_secret
        ),
    )
