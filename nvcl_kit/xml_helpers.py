from types import SimpleNamespace
import xml.etree.ElementTree as ET
from dateutil.parser import parse, ParserError


def clean_xml_parse(xml_str):
    ''' Filters out badly-formatted XML

    :param xml_str: XML string to parse
    :returns: XML ElementTree Element object, it will be empty if there was an error
    '''
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        return ET.Element('')
    return root

def parse_dates(ds_child):
    ''' Parses dates from '<Dataset>' element

    :param ds_child: XML children of '<Dataset>' element
    :returns: dict: keys are 'modified_date' and/or 'created_date', values are datetime objects
                    if no dates were found then an empty dict is returned
    '''
    date_dict = {}
    # Get the dates from the 'Dataset' elements
    for tag, key in [('./modifiedDate', 'modified_date'), ('./createdDate', 'created_date')]:
        date_str = ds_child.findtext(tag, default='')
        date_obj = None
        if date_str:
            # Try to parse the created and modified dates from the dataset attributes
            try:
                date_obj = parse(date_str)
                date_dict[key] = date_obj
            except ParserError:
                pass
    return date_dict

def parse_numerics(ds_child):
    ''' Parses numeric values from '<Dataset>' element

    :param ds_child: XML children of '<Dataset>' element
    :returns: dict: keys are 'start_depth' and/or 'end_depth', values are of type `float`.
                    If no depths were found then an empty dict is returned.
    '''
    numerics_dict = {}
    for tag, key in [('./DepthRange/start', 'start_depth'), ('./DepthRange/end', 'end_depth')]:
        num_str = ds_child.findtext(tag, default='')
        if num_str:
            # Try to parse the depth ranges from the dataset attributes
            try:
                numerics_dict[key] = float(num_str)
            except ValueError:
                pass
            except TypeError:
                pass
    return numerics_dict

def parse_dataset(ds_child):
    ''' Parses a <Dataset> element from get_dataset_collection()'''
    # Compulsory
    dataset_id = ds_child.findtext('./DatasetID', default='')
    dataset_name = ds_child.findtext('./DatasetName', default='')
    if not dataset_id or not dataset_name:
        return None
    # Optional
    dataset_obj = SimpleNamespace(
        dataset_id=dataset_id, dataset_name=dataset_name
    )
    for label, key in [
        ("borehole_uri", "./boreholeURI"),
        ("tray_id", "./trayID"),
        ("section_id", "./sectionID"),
        ("domain_id", "./domainID"),
        ("description", "./description"),
        ("download_link", "./downloadLink"),
    ]:
        val = ds_child.findtext(key, default="")
        if val:
            setattr(dataset_obj, label, val)
    # Look for created & modified dates
    for key, val in parse_dates(ds_child).items():
        setattr(dataset_obj, key, val)

    # Look for start and end depths
    for key, val in parse_numerics(ds_child).items():
        setattr(dataset_obj, key, val)

    return dataset_obj
