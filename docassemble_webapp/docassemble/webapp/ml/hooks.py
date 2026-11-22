import datetime
import json
import re
import codecs
import pickle
import os
from sqlalchemy import select
from docassemble.base.functions import package_data_filename
from docassemble.webapp.develop.common import project_name
from docassemble.webapp.extensions import db
from docassemble.webapp.files.savedfile import SavedFile
from docassemble.webapp.utils.filenames import directory_for
from docassemble.webapp.hooks.impl import hookimpl
from docassemble.webapp.utils.fixpickle import fix_pickle_obj
from docassemble.webapp.utils.logger import logmessage
from .common import is_package_ml
from .models import MachineLearning

@hookimpl
def write_ml_source(playground, playground_number, current_project, filename, finalize, *, source_directory=None, training_source=None, authority_used=None):
    if re.match(r'ml-.*\.json', filename):
        output = {}
        # A decimal owner followed by an optional letter-leading alphanumeric
        # project is unambiguous and preserves the legacy namespace spelling.
        if not isinstance(playground_number, int) or playground_number < 1 or not re.fullmatch('[A-Za-z][A-Za-z0-9]*', current_project):
            raise ValueError('Invalid owner/project namespace')
        prefix = 'docassemble.playground' + str(playground_number) + project_name(current_project) + ':data/sources/' + str(filename)
        for record in db.session.execute(select(MachineLearning.group_id, MachineLearning.independent, MachineLearning.dependent, MachineLearning.key).where(MachineLearning.group_id.startswith(prefix + ':', autoescape=True)).order_by(MachineLearning.id)).all():
            parts = record.group_id.split(':')
            if not is_package_ml(parts) or not record.group_id.startswith(prefix + ':'):
                continue
            if parts[2] not in output:
                output[parts[2]] = []
            the_independent = record.independent
            if the_independent is not None:
                the_independent = fix_pickle_obj(codecs.decode(bytearray(the_independent, encoding='utf-8'), 'base64'))
            the_dependent = record.dependent
            if the_dependent is not None:
                the_dependent = fix_pickle_obj(codecs.decode(bytearray(the_dependent, encoding='utf-8'), 'base64'))
            the_entry = {'independent': the_independent, 'dependent': the_dependent}
            if record.key is not None:
                the_entry['key'] = record.key
            output[parts[2]].append(the_entry)
        if source_directory is not None:
            path = os.path.join(source_directory, filename)
            if output:
                authority = 'database'
            elif training_source is not None:
                # Original owner-resolved source is the seed, NEVER staging bytes.
                # Deleting every DB row permits reseeding, as legacy start_from_file
                # does. No durable initialization/deletion marker exists.
                if (not isinstance(training_source, dict) or any(
                        not isinstance(group, str) or ':' in group or not isinstance(entries, list) or any(
                            not isinstance(entry, dict) or 'independent' not in entry or
                            set(entry) - {'independent', 'dependent', 'key', 'info'} for entry in entries)
                        for group, entries in training_source.items())):
                    raise ValueError('Invalid training seed')
                output = training_source
                authority = 'source'
                if os.path.exists(path):
                    os.unlink(path)  # Never reuse/merge a possibly stale staging file.
            elif os.path.exists(path):
                raise ValueError('Training authority is ambiguous')
            else:
                authority = 'empty'
            if authority_used is not None:
                authority_used.append(authority)
        if output or source_directory is not None:
            playground.fix()
            path = os.path.join(source_directory if source_directory is not None else directory_for(playground, current_project), filename)
            serialized = json.dumps(output, sort_keys=True, indent=2)
            try:
                with open(path, 'r', encoding='utf-8') as source:
                    unchanged = json.load(source) == json.loads(serialized)
            except (FileNotFoundError, ValueError):
                unchanged = False
            if unchanged and source_directory is None:
                return False
            playground.write_as_json(output, filename=filename, project=current_project)
            if finalize:
                playground.finalize()
            return True
    return False

@hookimpl
def fix_ml_files(playground_number, current_project):
    playground = SavedFile(playground_number, section='playgroundsources', fix=False)
    changed = False
    for filename in playground.list_of_files():
        if re.match(r'^ml-.*\.json', filename):
            playground.fix()
            try:
                if write_ml_source(playground, playground_number, current_project, filename, finalize=False):
                    changed = True
            except:
                logmessage("Error writing machine learning source file " + str(filename))
    if changed:
        playground.finalize()

@hookimpl
def ensure_training_loaded(interview):
    # parts = yaml_filename.split(':')
    # if len(parts) != 2:
    #     logmessage("ensure_training_loaded: could not read yaml_filename " + str(yaml_filename))
    #     return
    # source_filename = parts[0] + ':data/sources/ml-' + re.sub(r'\.ya?ml$', '', re.sub(r'.*/', '', parts[1])) + '.json'
    # logmessage("Source filename is " + source_filename)
    source_filename = interview.get_ml_store()
    parts = source_filename.split(':')
    if len(parts) == 3 and parts[0].startswith('docassemble.') and re.match(r'data/sources/.*\.json$', parts[1]):
        the_file = package_data_filename(source_filename)
        if the_file is not None:
            record = db.session.execute(select(MachineLearning.group_id).where(MachineLearning.group_id.like(source_filename + ':%'))).first()
            if record is None:
                if os.path.isfile(the_file):
                    with open(the_file, 'r', encoding='utf-8') as fp:
                        content = fp.read()
                    if len(content) > 0:
                        try:
                            href = json.loads(content)
                            if isinstance(href, dict):
                                nowtime = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
                                for group_id, train_list in href.items():
                                    if isinstance(train_list, list):
                                        for entry in train_list:
                                            if 'independent' in entry:
                                                depend = entry.get('dependent', None)
                                                if depend is not None:
                                                    new_entry = MachineLearning(group_id=source_filename + ':' + group_id, independent=codecs.encode(pickle.dumps(entry['independent']), 'base64').decode(), dependent=codecs.encode(pickle.dumps(depend), 'base64').decode(), modtime=nowtime, create_time=nowtime, active=True, key=entry.get('key', None))
                                                else:
                                                    new_entry = MachineLearning(group_id=source_filename + ':' + group_id, independent=codecs.encode(pickle.dumps(entry['independent']), 'base64').decode(), modtime=nowtime, create_time=nowtime, active=False, key=entry.get('key', None))
                                                db.session.add(new_entry)
                                db.session.commit()
                            else:
                                logmessage("ensure_training_loaded: source filename " + source_filename + " not used because it did not contain a dict")
                        except:
                            logmessage("ensure_training_loaded: source filename " + source_filename + " not used because it did not contain valid JSON")
                    else:
                        logmessage("ensure_training_loaded: source filename " + source_filename + " not used because its content was empty")
                else:
                    logmessage("ensure_training_loaded: source filename " + source_filename + " not used because it did not exist")
            else:
                logmessage("ensure_training_loaded: source filename " + source_filename + " not used because training data existed")
        else:
            logmessage("ensure_training_loaded: source filename " + source_filename + " did not exist")
    else:
        logmessage("ensure_training_loaded: source filename " + source_filename + " was not part of a package")
