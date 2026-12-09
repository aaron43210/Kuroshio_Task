# Configuration Loader (reads every YAML file once, checks it, and fails fast with a clear message)
#
# Problem : every number the system uses (tariff, emission factor, thresholds, idle bands)
#           must come from config with a source, never from code.
# Approach: read the YAML files into plain dicts, check the parts the code depends on,
#           and keep one Config object per process (loaded on first use).

import datetime
import hashlib
import json
import os
from zoneinfo import ZoneInfo

import yaml

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # services/shared/ -> root
CONFIG_DIR = os.environ.get('CONFIG_DIR', os.path.join(REPO_DIR, 'config'))
RULES_VERSION = 'r1'  # bump when the summary maths changes (stored on every summary row)

_config = None  # the one Config object of this process


class ConfigError(ValueError):
    """Raised when a config file is missing a value the code needs."""


def require(condition, message):
    """Purpose: stop start-up with a readable message when a config check fails.
    Arguments: condition - bool that must be true; message - what is wrong.
    Returns: nothing.
    Assumption: called only while loading config."""
    if not condition:
        raise ConfigError(message)


def read_yaml(name):
    """Purpose: read one YAML file from the config folder.
    Arguments: name - file name relative to CONFIG_DIR, e.g. 'machines.yaml'.
    Returns: the parsed dict."""
    path = os.path.join(CONFIG_DIR, name)
    require(os.path.exists(path), 'config file not found: ' + path)
    # 'with' closes the file automatically
    with open(path) as file:
        data = yaml.safe_load(file)
    require(isinstance(data, dict), name + ' must contain a mapping at the top level')
    return data


def parse_date(text, where):
    """Purpose: turn 'YYYY-MM-DD' into a date, naming the field on error."""
    try:
        return datetime.date.fromisoformat(str(text))
    except ValueError:
        raise ConfigError(where + ': not a date (YYYY-MM-DD): ' + str(text)) from None


class Config:
    """The whole configuration of one site, checked.

    Attributes:
        settings, machines, thresholds, site, catalog, scenario - the YAML contents
        tz        - ZoneInfo of the plant's local time
        interval_s, bucket_s - reading interval and summary piece length in seconds
    """

    def __init__(self, settings, machines_file, thresholds, site, catalog, scenario):
        self.settings = settings
        self.machines = machines_file['machines']
        self.nominal_voltage_v = float(machines_file['nominal_voltage_v'])
        self.thresholds = thresholds
        self.site = site
        self.catalog = catalog
        self.scenario = scenario
        self.tz = ZoneInfo(settings['timezone'])
        self.interval_s = int(settings['reading_interval_s'])
        self.bucket_s = int(settings['bucket_s'])
        self.final_grace_s = int(settings['final_grace_s'])
        self.check()

    def check(self):
        """Purpose: validate the parts of the config the code relies on (fail fast at start-up)."""
        # Check the time grid: a local day must be made of whole 10-minute pieces
        offset = datetime.datetime(2026, 1, 1, tzinfo=self.tz).utcoffset().total_seconds()
        require(offset % self.bucket_s == 0,
                'time zone offset must be a multiple of bucket_s (PRD 10.5)')
        require(self.bucket_s % self.interval_s == 0, 'bucket_s must be a multiple of reading_interval_s')
        require(self.settings['summaries']['context_s'] >= self.settings['summaries']['min_idle_s'],
                'summaries.context_s must be >= summaries.min_idle_s')

        # Check every machine has the fields the state rule needs
        for machine_id, machine in self.machines.items():
            for key in ('display_name', 'rated_kw', 'off_below_kw', 'run_above_kw', 'installed_at'):
                require(key in machine, 'machines.yaml: ' + machine_id + ' is missing ' + key)
            require(machine['off_below_kw'] <= machine['run_above_kw'],
                    'machines.yaml: ' + machine_id + ' off_below_kw must be <= run_above_kw')
            leader = machine.get('depends_on')
            require(leader is None or leader in self.machines,
                    'machines.yaml: ' + machine_id + ' depends_on unknown machine ' + str(leader))
            require(leader is None or self.machines[leader].get('depends_on') is None,
                    'machines.yaml: only one level of depends_on is supported')
            machine['installed_date'] = parse_date(machine['installed_at'], machine_id + '.installed_at')

        # Check tariffs and emission factors are versioned and sourced
        require(len(self.site.get('tariffs', [])) > 0, 'site file has no tariffs')
        require(len(self.site.get('emission_factors', [])) > 0, 'site file has no emission_factors')
        for tariff in self.site['tariffs']:
            for key in ('id', 'valid_from', 'slabs', 'surcharge_per_kwh', 'source'):
                require(key in tariff, 'tariff is missing ' + key)
            tariff['valid_date'] = parse_date(tariff['valid_from'], tariff['id'] + '.valid_from')
            require(tariff['slabs'][-1]['up_to_kwh'] is None, tariff['id'] + ': last slab must have up_to_kwh: null')
        for factor in self.site['emission_factors']:
            for key in ('id', 'valid_from', 'kg_per_kwh', 'source'):
                require(key in factor, 'emission factor is missing ' + key)
            factor['valid_date'] = parse_date(factor['valid_from'], factor['id'] + '.valid_from')

        # Check every catalog measure has a unit, a kind and its aggregations
        for name, measure in self.catalog['measures'].items():
            for key in ('unit', 'kind', 'aggs', 'meaning'):
                require(key in measure, 'catalog.yaml: ' + name + ' is missing ' + key)

    # ---------- look-ups used everywhere ----------

    def machine(self, machine_id):
        """Purpose: return one machine's config dict, or None if the id is unknown."""
        return self.machines.get(machine_id)

    def machine_ids(self):
        """Purpose: all machine ids in name order (the lock order, see services/ingest/store.py)."""
        return sorted(self.machines.keys())

    def dependents_of(self, machine_id):
        """Purpose: machines whose state depends on this one (the pump follows the extruder)."""
        found = []
        for other_id, other in self.machines.items():
            if other.get('depends_on') == machine_id:
                found.append(other_id)
        return sorted(found)

    def tariff_for(self, day):
        """Purpose: the tariff valid on a local day (the newest one whose valid_from <= day).
        Returns: tariff dict, or None if the day is before every tariff."""
        chosen = None
        for tariff in self.site['tariffs']:
            if tariff['valid_date'] <= day:
                if chosen is None or tariff['valid_date'] > chosen['valid_date']:
                    chosen = tariff
        return chosen

    def ef_for(self, day):
        """Purpose: the grid emission factor valid on a local day (same rule as tariff_for)."""
        chosen = None
        for factor in self.site['emission_factors']:
            if factor['valid_date'] <= day:
                if chosen is None or factor['valid_date'] > chosen['valid_date']:
                    chosen = factor
        return chosen

    def fingerprint(self, section):
        """Purpose: short hash of one config section, so start-up can warn when rules changed.
        Arguments: section - 'summaries', 'pricing' or 'alerts'."""
        if section == 'summaries':
            content = {'summaries': self.settings['summaries'], 'machines': self.machines,
                       'rules_version': RULES_VERSION}
        elif section == 'pricing':
            content = {'tariffs': self.site['tariffs'], 'ef': self.site['emission_factors']}
        else:
            content = self.thresholds
        text = json.dumps(content, sort_keys=True, default=str)
        return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def get_config():
    """Purpose: load and check the config once per process, then reuse it.
    Returns: the Config object.
    Assumption: SITE env variable names a file in config/sites/ (default 'rak')."""
    global _config
    if _config is None:
        site_name = os.environ.get('SITE', 'rak')
        _config = Config(settings=read_yaml('settings.yaml'),
                         machines_file=read_yaml('machines.yaml'),
                         thresholds=read_yaml('thresholds.yaml'),
                         site=read_yaml(os.path.join('sites', site_name + '.yaml')),
                         catalog=read_yaml('catalog.yaml'),
                         scenario=read_yaml('scenario.yaml'))
    return _config


if __name__ == "__main__":
    # Demo: load the config and print what the code will use
    cfg = get_config()
    print('Machines:', cfg.machine_ids())
    print('Tariff on 2026-11-20:', cfg.tariff_for(datetime.date(2026, 11, 20))['id'])
    print('Emission factor on 2026-11-20:', cfg.ef_for(datetime.date(2026, 11, 20))['kg_per_kwh'])
    print('Dependents of extrusion_line:', cfg.dependents_of('extrusion_line'))
