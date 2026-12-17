"""
This module is the main interface used to NVCL borehole data from the NVCL services.
"""

import sys

import xml.etree.ElementTree as ET
from collections import OrderedDict
import itertools
import logging
import json
from types import SimpleNamespace

from shapely import MultiPolygon, Polygon, LinearRing

from nvcl_kit.svc_interface import _ServiceInterface

from nvcl_kit.wfs_helpers import get_borehole_list
from nvcl_kit.xml_helpers import clean_xml_parse, parse_dataset, parse_dates, parse_numerics
from urllib.parse import urlparse

ENFORCE_IS_PUBLIC = True
''' Enforce the 'is_public' flag , i.e. any data with 'is_public' set to 'false'
    will be ignored
'''

LOG_LVL = logging.INFO
''' Initialise debug level, set to 'logging.INFO' or 'logging.DEBUG'
'''

# Set up debugging
LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(LOG_LVL)

if not LOGGER.hasHandlers():

    # Create logging console handler
    HANDLER = logging.StreamHandler(sys.stdout)

    # Create logging formatter
    FORMATTER = logging.Formatter('%(name)s -- %(levelname)s - %(funcName)s: %(message)s')

    # Add formatter to ch
    HANDLER.setFormatter(FORMATTER)

    # Add handler to LOGGER and set level
    LOGGER.addHandler(HANDLER)

TIMEOUT = 2
''' Timeout for querying WFS and NVCL services (seconds)
'''

MAX_DEPTH = 10000.0
''' Default maximum depth to search for boreholes
'''

MIN_DEPTH = 0.0
''' Default minimum depth to search for boreholes
'''


def bgr2rgba(bgr):
    ''' Converts BGR colour integer into an RGB tuple

    :param bgr: BGR colour integer
    :returns: RGBA float tuple
    '''
    return ((bgr & 255) / 255.0, ((bgr & 65280) >> 8) / 255.0, (bgr >> 16) / 255.0, 1.0)


class NVCLReader:
    ''' A class to extract NVCL borehole data (see README.md for details)
    '''

    def __init__(self, param_obj, wfs=None, log_lvl=None, skip_bhlist=False, use_nds=False, retries=None, retry_backoff=None):
        '''
        :param param_obj: SimpleNamespace() object with parameters.
          It is recommended to utilise the 'param_builder' function to create it.

          ::

              e.g. param_obj = param_builder('sa')

          But if you want to create your own then here are the details:

          param_obj fields are:

            * NVCL_URL - URL of NVCL service
            * WFS_URL - URL of WFS service, GeoSciML V4.1 BoreholeView
            * PROV - provider e.g. 'nt' 'wa' etc.
            * DEPTHS - (optional) Tuple of range of depths (min,max) [metres]
            * POLYGON - (optional) 2D 'shapely.Polygon' y/x axis order EPSG:4326, limit to boreholes inside this polygon
            * BBOX - (optional) 2D bounding box in EPSG:4326, only boreholes within box are retrieved
            * MAX_BOREHOLES - (optional) Maximum number of boreholes to retrieve. If < 1 then all boreholes are loaded

          ::

              e.g.
              from types import SimpleNamespace
              from shapely import Polygon
              param_obj = SimpleNamespace()
              param_obj.BBOX = { "west": 132.76, "south": -28.44, "east": 134.39, "north": -26.87 }
              # Or use a POLYGON instead of a BBOX - Note the y/x axis ordering
              param_obj.POLYGON = Polygon( ((-28.44, 132.76), (-26.87, 132.76), (-26.87, 134.39), (-28.44, 134.39), (-28.44, 132.76)) )
              param_obj.DEPTHS = (100.0, 900.0)
              param_obj.WFS_URL = "http://blah.blah.blah/geoserver/wfs"
              param_obj.NVCL_URL = "https://blah.blah.blah/nvcl/NVCLDataServices"
              param_obj.MAX_BOREHOLES = 20
              param_obj.PROV = 'blah'

        :param wfs: DEPRECATED optional owslib 'WebFeatureService' object
        :param use_nds: optional. If True, do not call WFS to get boreholes, instead use NVCLDataServices to gather boreholes
        :param log_lvl: optional logging level (see 'logging' package),
                        default is logging.INFO
        :param skip_bhlist: optional fast init NVCLReader without loading the bhlist
        :param retries: optional. Override the number of retries for HTTP requests to NVCL services.
        :param retry_backoff: optional. Override the backoff factor for retries.

        **NOTE:**
            * **Check if 'wfs' is not 'None' to see if any boreholes were found**
            * **Check if 'wfs_error' is 'True' when there is a provider error**
        '''
        # Set log level
        if log_lvl and isinstance(log_lvl, int):
            LOGGER.setLevel(log_lvl)

        # If None then no boreholes were found
        self.wfs = None
        # Will be set to True if there are any errors
        self.wfs_error = False
        # List of SimpleNamespace objects with attributes taken from boreholes WFS GetFeature request
        self.borehole_list = []

        # Check param_obj
        if not isinstance(param_obj, SimpleNamespace):
            LOGGER.warning("'param_obj' is not a SimpleNamespace() object")
            return
        self.param_obj = param_obj

        # Check POLYGON value, it should be a shapely 'Polygon' or 'MultiPolygon', but still support 'LinearRing' for
        # backwards compatibility
        if hasattr(self.param_obj, 'POLYGON'):
            self.param_obj.BBOX = None
            if not isinstance(self.param_obj.POLYGON, (Polygon, LinearRing, MultiPolygon)):
                LOGGER.warning("'POLYGON' parameter is not a shapely.Polygon or shapely.MultiPolygon")
                return

        # Check BBOX value
        elif hasattr(self.param_obj, 'BBOX'):
            self.param_obj.POLYGON = None
            if not isinstance(self.param_obj.BBOX, dict):
                LOGGER.warning("'BBOX' parameter is not a dict")
                return

            # Check BBOX dict values
            for dir in ["west", "south", "east", "north"]:
                if dir not in self.param_obj.BBOX:
                    LOGGER.warning(f"BBOX['{dir}'] parameter is missing")
                    return
                if not isinstance(self.param_obj.BBOX[dir], float) and \
                   not isinstance(self.param_obj.BBOX[dir], int):
                    LOGGER.warning(f"BBOX['{dir}'] parameter is not a number")
                    return
        else:
            # If neither BBOX nor POLYGON is defined, use default BBOX
            self.param_obj.BBOX = None
            self.param_obj.POLYGON = None

        # Check DEPTHS parameter
        if hasattr(self.param_obj, "DEPTHS"):
            depths = self.param_obj.DEPTHS
            if not isinstance(depths, tuple):
                LOGGER.warning("'DEPTHS' parameter is not a tuple")
                return
            if len(depths) != 2:
                LOGGER.warning("'DEPTHS' parameter does not have length of 2")
                return
            if type(depths[0]) not in [int, float] or type(depths[1]) not in [int, float]:
                LOGGER.warning("'DEPTHS' parameter does not contain numerics")
                return
            if depths[0] >= depths[1]:
                LOGGER.warning("'DEPTHS' parameter minimum is not less then maximum")
                return
            self.min_depth = depths[0]
            self.max_depth = depths[1]
        else:
            self.min_depth = MIN_DEPTH
            self.max_depth = MAX_DEPTH

        # Check WFS_URL value
        if not hasattr(self.param_obj, 'WFS_URL'):
            LOGGER.warning("'WFS_URL' parameter is missing")
            return
        if not isinstance(self.param_obj.WFS_URL, str):
            LOGGER.warning("'WFS_URL' parameter is not a string")
            return

        # Check NVCL_URL value
        if not hasattr(self.param_obj, 'NVCL_URL'):
            LOGGER.warning("'NVCL_URL' parameter is missing")
            return
        if not isinstance(self.param_obj.NVCL_URL, str):
            LOGGER.warning("'NVCL_URL' parameter is not a string")
            return

        # Check MAX_BOREHOLES value
        if not hasattr(self.param_obj, 'MAX_BOREHOLES'):
            self.param_obj.MAX_BOREHOLES = 0
        if not isinstance(self.param_obj.MAX_BOREHOLES, int):
            LOGGER.warning("'MAX_BOREHOLES' parameter is not an integer")
            return

        # Check USE_CQL
        if not hasattr(self.param_obj, 'USE_CQL'):
            self.param_obj.USE_CQL = True
        if not isinstance(self.param_obj.USE_CQL, bool):
            LOGGER.warning("'USE_CQL' parameter is not boolean")
            return

        # If retries/backoff is supplied override the defaults in _ServiceInterface
        retry_kwargs = {}
        if retries is not None:
            if not isinstance(retries, int) or retries < 0:
                LOGGER.warning("'retries' parameter is not a non-negative integer")
                return
            retry_kwargs['retries'] = retries
        if retry_backoff is not None:
            if not isinstance(retry_backoff, (int, float)) or retry_backoff < 0:
                LOGGER.warning("'retry_backoff' parameter is not a non-negative number")
                return
            retry_kwargs['backoff_factor'] = retry_backoff
        
        # Initialise interface to NVCL service
        if hasattr(self.param_obj, "CACHE_PATH"):
            self.svc = _ServiceInterface(
                self.param_obj.NVCL_URL,
                TIMEOUT,
                self.param_obj.CACHE_PATH,
                **retry_kwargs
            )
        else:
            self.svc = _ServiceInterface(
                self.param_obj.NVCL_URL,
                TIMEOUT,
                **retry_kwargs
            )

        # If gathering boreholes via NVCLDataServices
        if use_nds:
            self.borehole_list = []
            for bhuri in self.get_bhuri_list():
                f = SimpleNamespace()
                # Get NVCL_ID
                path = urlparse(bhuri).path
                f.nvcl_id = path.rstrip("/").split("/")[-1] if path.rstrip("/") else ""
                f.x = 0.0
                f.y = 0.0
                f.z = 0.0

                # Get HREF
                f.href = bhuri

                # Loop over possible values (from GeoSciML BoreholeView v4.1) and 'tenement' + 'project'
                for to_attr in ('identifier', 'name', 'description', 'purpose', 'status', 'drillingMethod', 'operator', 'driller', 'drillStartDate', 'drillEndDate', 'startPoint', 'inclinationType', 'boreholeMaterialCustodian', 'boreholeLength_m', 'elevation_m', 'elevation_srs', 'positionalAccuracy', 'source', 'parentBorehole_uri', 'metadata_uri', 'genericSymbolizer', 'tenement', 'project'):
                    setattr(f, to_attr, '')
                if f.nvcl_id != "":
                    self.borehole_list.append(f)
            self.wfs_error = False
            self.wfs = True

        # If gathering boreholes via WFS
        elif not skip_bhlist:
            self.borehole_list, self.wfs_error, self.wfs = get_borehole_list(self.param_obj)
            # Filter out boreholes which NTGS says are NVCL but don't have any published data...
            # N.B. NTGS has differences in case, and use of SPACE vs UNDERSCORE in their borehole URIs. They also may use '/' in the borehole ID!
            if self.param_obj.PROV.upper() == "NT":
                bhuri_list = self.get_bhuri_list()
                bhuri_list = [urlparse(uri).path.replace('/resource/feature/ntgs/borehole/','').rstrip('/').upper().replace(' ', '_') for uri in bhuri_list]
                self.borehole_list = [f for f in self.borehole_list if f.nvcl_id.upper().replace(" ", "_") in bhuri_list]


    def get_borehole_data(
        self, log_id, height_resol, class_name, top_n=1, remove_invalid=True
    ):
        """Retrieves borehole mineral data for a borehole, will only return mineral class data

        :param log_id: borehole log identifier, string e.g. 'ce2df1aa-d3e7-4c37-97d5-5115fc3c33d' This is the first id from the list of triplets [log id, log type, log name] fetched from API calls such as 'get_logs_data()'
        :param height_resol: height resolution, float
        :param class_name: name of scalar class, returned in output for informational purposes
        :param top_n: optional number
        :returns: dict: key - depth, float; value - if top_n=1 then  SimpleNamespace( 'colour'= RGBA float tuple, 'className'= class name, 'classText'= mineral name ) & if top_n>1 then [ SimpleNamespace(..) .. ]
        """
        LOGGER.debug(f"get_borehole_data({log_id}, {height_resol}, {class_name}, {top_n}")
        # Check top_n parameter
        if top_n < 1:
            LOGGER.warning("top_n parameter has invalid value, setting to default")
            top_n = 1

        # Send HTTP request, get response
        json_data = self.svc.get_downsampled_data(
            log_id,
            interval=height_resol,
            outputformat="json",
            startdepth=self.min_depth,
            enddepth=self.max_depth,
        )
        if not json_data:
            LOGGER.debug(f"no json_data = {json_data}")
            return OrderedDict()
        LOGGER.debug(f"json_data = {json_data[:100]}")
        meas_list = []
        depth_dict = OrderedDict()
        try:
            meas_list = json.loads(json_data)
        except json.decoder.JSONDecodeError as jde:
            LOGGER.debug(f"Cannot parse response from server {jde}")
        else:
            # Sometimes meas_list is None
            if isinstance(meas_list, list):
                # Sort then group by depth
                sorted_meas_list = sorted(meas_list, key=lambda x: x['roundedDepth'])
                for depth, group in itertools.groupby(sorted_meas_list, lambda x: x['roundedDepth']):
                    # Filter out invalid and non-mineral class values
                    if remove_invalid:
                        clean_group = itertools.filterfalse(
                            lambda x: x.get("classText", "INVALID").upper()
                            in ["INVALID", "NOTAROK"],
                            group,
                        )
                    else:
                        clean_group = group

                    # Make a dict keyed on depth, value is element with largest count
                    try:
                        sorted_elem = sorted(clean_group, key=lambda x: x['classCount'], reverse=True)
                    except ValueError:
                        # Sometimes 'filtered_group' is empty
                        LOGGER.warning(f"No valid values at depth {depth}")
                        continue
                    # If found no data skip
                    if len(sorted_elem) == 0:
                        continue
                    depth_dict[depth] = []
                    for elem in sorted_elem[:top_n]:
                        data_point = SimpleNamespace()
                        col = bgr2rgba(elem['colour'])
                        kv_dict = {'className': class_name, **elem, 'colour': col}
                        del kv_dict['roundedDepth']
                        for key, val in kv_dict.items():
                            setattr(data_point, key, val)
                        depth_dict[depth].append(data_point)
                    # If there's only one element in list, then substitute list with element
                    if top_n == 1 and len(depth_dict[depth]) == 1:
                        depth_dict[depth] = depth_dict[depth][0]

        LOGGER.debug(f"Returning {depth_dict}")
        return depth_dict

    def get_datasetid_list(self, nvcl_id):
        ''' Retrieves a list of dataset ids

        :param nvcl_id: NVCL 'holeidentifier' parameter, the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'
        :returns: a list of dataset ids
        '''
        response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        datasetid_list = []
        for child in root.findall('./Dataset'):
            dataset_id = child.findtext('./DatasetID', default='')
            if dataset_id:
                datasetid_list.append(dataset_id)
        return datasetid_list

    def get_dataset_list(self, nvcl_id):
        ''' Retrieves a list of dataset objects

        :param nvcl_id: NVCL 'holeidentifier' parameter, the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'
        :returns: a list of SimpleNamespace objects, attributes are: dataset_id, dataset_name, borehole_uri, tray_id, section_id, domain_id, created_date, (optional datetime object), modified_date (optional datetime object)
        '''
        response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        dataset_list = []
        for child in root.findall('./Dataset'):
            if dataset_obj := parse_dataset(child):
                dataset_list.append(dataset_obj)
        return dataset_list

    def get_dataset(self, dataset_id):
        ''' Retrieves a specific dataset by its datasetid rather than borehole id (holeidentifier)

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :returns: a single SimpleNamespace object, attributes are: dataset_id, dataset_name, borehole_uri, tray_id, section_id, domain_id, created_date, (optional datetime object), modified_date (optional datetime object)
        '''

        response_str = self.svc.get_dataset_collection(nvcl_id=None, dataset_id=dataset_id)
        if not response_str:
            return None
        root = clean_xml_parse(response_str)
        if child := root.find('./Dataset'):
            return parse_dataset(child)
        else:
            return None

    def get_all_imglogs(self, dataset_id):
        ''' Retrieves a list of all log objects from mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :returns: a list of SimpleNamespace() objects, attributes are: log_id, log_name, sample_count. On error returns empty list
        '''
        return self._filter_mosaic_logs(dataset_id)

    def get_mosaic_imglogs(self, dataset_id):
        ''' Retrieves a list of 'Mosaic' log objects from mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :return: a list of SimpleNamespace objects. Fields are: 'log_id', 'log_name', 'sample_count'. On error returns an empty list.
        '''
        return self._filter_mosaic_logs(dataset_id, 'Mosaic')

    def get_tray_thumb_imglogs(self, dataset_id):
        ''' Retrieves a list of 'Tray Thumbnail Images' log objects from mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :return: a list of SimpleNamespace objects. Fields are: 'log_id', 'log_name', 'sample_count'. On error returns an empty list.
        '''
        return self._filter_mosaic_logs(dataset_id, 'Tray Thumbnail Images')

    def get_tray_imglogs(self, dataset_id):
        ''' Retrieves 'Tray Image' log objects from mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :return: a list of SimpleNamespace objects. Fields are: 'log_id', 'log_name', 'sample_count'. On error returns an empty list.
        '''
        return self._filter_mosaic_logs(dataset_id, 'Tray Images')

    def get_imagery_imglogs(self, dataset_id):
        ''' Retrieves 'Imagery' log objects from mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :return: a list of SimpleNamespace objects. Fields are: 'log_id', 'log_name', 'sample_count'. On error returns an empty list.
        '''

        return self._filter_mosaic_logs(dataset_id, 'Imagery')

    def _filter_mosaic_logs(self, dataset_id, target_log_name='*'):
        ''' Retrieves logs with a particular name using log collection mosaic service

        :param dataset_id: dataset id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :param target_log_name: (optional) log name to search for. Default is '*' which retrieves all logs
        :return: a list of SimpleNamespace objects. Fields are: log_id, log_name, sample_count
        '''
        response_str = self.svc.get_log_collection(dataset_id, True)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        dataset_list = []
        for child in root.findall('./Log'):
            log_id = child.findtext('./LogID', default='')
            log_name = child.findtext('./LogName', default='')
            try:
                sample_count = int(child.findtext('./SampleCount', default=0))
            except ValueError:
                sample_count = 0.0
            if not log_id or not log_name:
                continue
            if target_log_name.lower() == log_name.lower() or target_log_name == '*':
                dataset_obj = SimpleNamespace(log_id=log_id,
                                              log_name=log_name,
                                              sample_count=sample_count)
                dataset_list.append(dataset_obj)
        return dataset_list

    def get_mosaic_image(self, log_id, **options):
        ''' Retrieves images of NVCL core trays

        :param log_id: obtained through calling 'get_mosaic_imglogs()' or 'get_tray_thumb_imglogs()' or 'get_tray_image_imglogs()' or 'get_imagery_imglogs()'
        :param options: optional parameters:
                 width: number of column the images are to be displayed, default value=3 (set width to 1 for full size images)
                 startsampleno: the first sample image to be displayed, default value=0
                 endsampleno: the last sample image to be displayed, default value=99999

        :returns: NVCL core tray images
        '''
        return self.svc.get_mosaic(log_id, **options)

    def get_tray_thumb_html(self, dataset_id, log_id, **options):
        ''' Gets core tray thumbnail images as HTML

        :param dataset_id: obtained through calling 'get_datasetid_list()'
        :param log_id: obtained through calling 'get_tray_thumb_imglogs()'
        :param width: specify the number of column the images are to be displayed, default value=3
        :param startsampleno: the first sample image to be displayed, default value=0
        :param endsampleno: the last sample image to be displayed, default value=99999

        :returns: thumbnail image in HTML format
        '''
        return self.svc.get_mosaic_tray_thumbnail(dataset_id, log_id, **options)

    def get_tray_thumb_jpg(self, log_id, sample_no='0'):
        ''' Gets core tray thumbnail images as JPEG

        :param log_id: obtained through calling 'get_tray_thumb_imglogs()'
        :param sample_no: sample number, string e.g. '0','1','2'...  optional, default is '0'

        :returns: thumbnail image in JPEG format
        '''
        return self.svc.get_display_tray_thumb(log_id, sample_no)
    
    def get_image(self, log_id, sample_no, dataset_id=None,uncorrected=True):
        ''' Retrieves an image (JPEG) of a single NVCL core sample

        :param log_id: obtained through calling 'get_tray_imglogs()'
        :param sample_no: sample number, string e.g. '0','1','2'...
        :param dataset_id: optional, obtained through calling 'get_datasetid_list()' (may improve performance if specified)
        :param uncorrected: optional, if True will return the raw uncorrected image, default value=False

        :returns: image in JPEG format
        '''
        return self.svc.get_image(log_id, sample_no, dataset_id=dataset_id, uncorrected=uncorrected)

    def get_tray_depths(self, log_id):
        ''' Gets tray depths

        :param log_id: obtained through calling 'get_tray_thumb_imglogs()' or 'get_tray_imglogs()'

        :returns: a list of SimpleNamespace objects, with attributes: 'sample_no', 'start_value' and 'end_value'
        '''
        response_str = self.svc.get_image_tray_depth(log_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        image_tray_list = []
        for child in root.findall('./ImageTray'):
            sample_no = child.findtext('./SampleNo', default='')
            start_value = child.findtext('./StartValue', default='')
            end_value = child.findtext('./EndValue', default='')
            if not sample_no or not start_value or not end_value:
                continue
            image_tray_obj = SimpleNamespace(sample_no=sample_no,
                                             start_value=start_value,
                                             end_value=end_value)
            image_tray_list.append(image_tray_obj)
        return image_tray_list

    def get_scalar_logs(self, dataset_id):
        ''' Retrieves a list of log objects for scalar plot service

        :param dataset_id: dataset_id, taken from 'get_datasetid_list()' or 'get_dataset_list()'

        :returns: a list of SimpleNamespace() objects, attributes are: log_id, log_name, is_public, log_type, algorithm_id, mask_log_id. 'mask_log_id' is not supported by all services and may be an empty string. On error returns empty list
        '''
        response_str = self.svc.get_log_collection(dataset_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        log_list = []
        for child in root.findall('./Log'):
            log_id = child.findtext('./LogID', default='')
            log_name = child.findtext('./logName', default='')
            is_public = child.findtext('./ispublic', default='')
            if ENFORCE_IS_PUBLIC and is_public and is_public.upper() == 'FALSE':
                continue
            log_type = child.findtext('./logType', default='')
            algorithm_id = child.findtext('./algorithmoutID', default='')
            mask_log_id = child.findtext('maskLogID', default='')
            # Only types 1,2,5,6 can be used
            if log_id and log_name and log_type in ['1', '2', '5', '6'] and algorithm_id:
                log = SimpleNamespace(log_id=log_id,
                                      log_name=log_name,
                                      is_public=is_public,
                                      log_type=log_type,
                                      algorithm_id=algorithm_id,
                                      mask_log_id=mask_log_id)
                log_list.append(log)
        return log_list

    def get_scalar_data(self, log_id_list):
        ''' Downloads scalar data in CSV format

        :param log_id_list: a list of log ids obtained through calling 'get_scalar_logs()'

        :returns: scalar data in CSV format
        '''
        return self.svc.download_scalar(log_id_list)

    def get_sampled_scalar_data(self, log_id, **options):
        ''' Returns data in downsampled format, to a certain height resolution

        :param log_id: obtained through calling 'get_scalar_logs()'
        :param outputformat: (optional) string 'csv' or 'json'
        :param startdepth: (optional) start of depth range, in metres from borehole
            collar
        :param enddepth: (optional) end of depth range, in metres from borehole
            collar
        :param interval: (optional) resolution to bin or average over
        '''
        return self.svc.get_downsampled_data(log_id, **options)

    def plot_scalar_png(self, log_id, **options):
        ''' Draws a plot as an image in PNG format.

        :param log_id: obtained through calling 'get_scalar_logs()'
        :param startdepth: (optional) the start depth of a borehole collar,
             default value=0
        :param enddepth: (optional) the end depth of a borehole collar,
             default value=99999
        :param samplinginterval: (optional) the interval of the sampling,
             default value=1
        :param width: (optional) the width of the image in pixel, default value=300
        :param height: (optional) the height of the image in pixel,
             default value=600
        :param graphtype: (optional) an integer range from 1 to 3,
             1=Stacked Bar Chart, 2=Scattered Chart, 3=Line Chart, default value=1
        :param legend: (optional) value=1 or 0, 1 - indicates to show the legend,
             0 to hide it, optional, default to 1

        :returns: a 2d plot as a PNG image
        '''
        return self.svc.get_plot_scalar(log_id, **options)

    def plot_scalars_html(self, log_id_list, **options):
        ''' Draws multiple plots, returned in HTML format

        :param log_id_list: a list of up to 6 log ids, obtained through calling
               'get_scalar_logs()'
        :param startdepth: (optional) the start depth of a borehole collar,
             default value=0
        :param enddepth: (optional) the end depth of a borehole collar,
             default value=99999
        :param samplinginterval: (optional) the interval of the sampling,
             default value=1
        :param width: (optional) the width of the image in pixel,
             default value=300
        :param height: (optional) the height of the image in pixel,
             default value=600
        :param graphtype: (optional) an integer range from 1 to 3,
             1=Stacked Bar Chart, 2=Scattered Chart, 3=Line Chart, default value=1
        :param legend: (optional) value=yes or no, if yes - indicate to show the
             legend, default to yes

        :returns: one or more 2d plots as HTML
        '''
        # NB: Service only plots the first 6 log ids
        return self.svc.get_plot_multi_scalar(log_id_list[:6], **options)

    def get_classifications(self, log_id=None, algorithm_id=None):
        """generate a list of classifications available for a standard algorithm or free classification type scalar.

        :param log_id: a list of log ids obtained through calling 'get_scalar_logs()'
        :param algorithm_id: obtained from the getAlgorithms service

        :returns: scalar data in CSV format
        """

        if log_id is not None:
            class_str = self.svc.get_classifications(log_id=log_id)
        elif algorithm_id is not None:
            class_str = self.svc.get_classifications(
                algorithm_id=algorithm_id
            )
        else:
            LOGGER.warning("Either 'log_id' or 'algorithm_id' must be supplied")
            return {}
        
        try:
            xml_tree = ET.fromstring(class_str)
            class_dict = {}
            for class_elem in xml_tree:
                class_dict[class_elem.find("classText").text] = {
                    "colour": bgr2rgba(int(class_elem.find("colour").text)),
                    "index": class_elem.find("index").text,
                }
        except ET.ParseError as pe_exc:
            LOGGER.debug(f"get_classifications() failed to parse response: {pe_exc}")
            return {}
        return class_dict
    
    def get_algorithms(self):
        ''' Gets a dict of algorithm output ids and their versions

        :returns: a dict of { 'algorithmOutputId1': 'version1', 'algorithmOutputId2': 'version2', ... }
        '''
        alg_str = self.svc.get_algorithms()
        try:
            xml_tree = ET.fromstring(alg_str)
            algver_dict = {}
            for alg in xml_tree.findall('algorithms/outputs/versions'):
                alg_id = alg.find('algorithmoutputID')
                ver = alg.find('version')
                if alg_id is not None and ver is not None:
                    algver_dict[alg_id.text] = ver.text
        except ET.ParseError as pe_exc:
            LOGGER.debug(f"get_algorithms() failed to parse response: {pe_exc}")
            return {}
        return algver_dict

    def get_bhuri_list(self):
        ''' Retrieves all borehole URIs

        :returns: list of URIs as strings
        '''
        response_str = self.svc.get_dataset_collection('all', headersonly='yes')
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        bhuri_list = []
        for ds_child in root.findall('./Dataset'):
            bhuri = ds_child.findtext('boreholeURI', default='')
            if bhuri != '':
                bhuri_list.append(bhuri)
        return bhuri_list

    def get_logs_data(self, nvcl_id, dataset_id=None, dataset_name=None, last_only=False):
        """Retrieves a set of generic log data for a particular borehole, given an nvcl id

        :param nvcl_id: NVCL 'holeidentifier' parameter,
                        the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'
        :param dataset_id: dataset_id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
        :param dataset_name: optional, if specified will only return logs for this dataset name (case insensitive)
        :param last_only: optional, if True will only return the last log for each dataset

        :returns: a list of SimpleNamespace() objects with attributes:
                    log_id, log_name, is_public, log_type, algorithm_id, mask_log_id,
                    created_date, modified_date (optional datetime objects not supported by all services)
                    NB: 'mask_log_id' is not supported by all services and may be an empty string
        """

        if dataset_id:
            response_str = self.svc.get_dataset_collection(nvcl_id=None, dataset_id=dataset_id)
        else:
            response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        log_list = []
        for ds_child in root.findall("./Dataset"):
            if dataset_name is not None and ds_child.findtext("DatasetName", default="").lower() != dataset_name.lower():
                continue
            if last_only:
                log_list = []
            # Get the dates from the 'Dataset' elements
            date_dict = parse_dates(ds_child)
            # Get the log data from the 'Logs' elements
            for log_child in ds_child.findall("./Logs/Log"):
                log_id = log_child.findtext("LogID", default="")
                log_name = log_child.findtext("logName", default="")
                is_public = log_child.findtext("ispublic", default="")
                log_type = log_child.findtext("logType", default="")
                algorithm_id = log_child.findtext("algorithmoutID", default="")
                mask_log_id = log_child.findtext("maskLogID", default="")
                if log_name != "" and log_id != "":
                    log_obj = SimpleNamespace(
                        log_id=log_id,
                        log_name=log_name,
                        is_public=is_public,
                        log_type=log_type,
                        algorithm_id=algorithm_id,
                        mask_log_id=mask_log_id,
                    )
                    # Set dates, if they were found
                    for key, val in date_dict.items():
                        setattr(log_obj, key, val)
                    log_list.append(log_obj)
        return log_list

    def get_imagelog_data(self, nvcl_id):
        ''' Retrieves a set of image log data for a particular borehole

        :param nvcl_id: NVCL 'holeidentifier' parameter,
                        the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'

        :returns: a list of SimpleNamespace() objects with attributes:
                  log_id, log_name, sample_count, modified_date (optional)
        '''
        response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        log_list = []
        for ds_child in root.findall('./Dataset'):
            date_dict = parse_dates(ds_child)
            for log_child in ds_child.findall('./ImageLogs/Log'):
                log_name = log_child.findtext('LogName', default='')
                log_id = log_child.findtext('LogID', default='')
                sample_count = log_child.findtext('SampleCount', default='')
                if log_name != '' and log_id != '':
                    log_obj = SimpleNamespace(log_id=log_id, log_name=log_name, sample_count=sample_count)
                    for key, val in date_dict.items():
                        setattr(log_obj, key, val)
                    log_list.append(log_obj)
        return log_list

    def get_spectrallog_data(self, nvcl_id, dataset_id=None):
        ''' Retrieves a set of spectral log data for a particular borehole

        :param nvcl_id: NVCL 'holeidentifier' parameter,
                        the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'
        :param dataset_id: dataset_id, taken from 'get_datasetid_list()' or 'get_dataset_list()'
                        
        :returns: a list of SimpleNamespace() objects with attributes:
                  log_id, log_name, wavelength_units, sample_count, script,
                  wavelengths
        '''

        if dataset_id:
            response_str = self.svc.get_dataset_collection(nvcl_id=None, dataset_id=dataset_id)
        else:
            response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        logid_list = []
        for child in root.findall('./*/SpectralLogs/SpectralLog'):
            log_id = child.findtext('./logID', default='')
            log_name = child.findtext('./logName', default='')
            wavelength_units = child.findtext('./wavelengthUnits', default='')
            try:
                sample_count = int(child.findtext('./sampleCount', default=0))
            except ValueError:
                sample_count = 0
            script_raw = child.findtext('./script', default='')
            script_str = script_raw.replace('; ', ';')
            script_str_list = script_str.split(';')
            script_dict = {}
            for assgn in script_str_list:
                var, eq, val = assgn.partition('=')
                if var and eq == '=':
                    script_dict[var] = val
            wavelengths = child.findtext('./wavelengths', default='')
            try:
                wv_list = [float(wv_str) for wv_str in wavelengths.split(',')]
            except ValueError:
                wv_list = []
            logid_list.append(SimpleNamespace(log_id=log_id, log_name=log_name, wavelength_units=wavelength_units,
                                              sample_count=sample_count, script_raw=script_raw, script=script_dict,
                                              wavelengths=wv_list))
        return logid_list

    def get_spectrallog_datasets(self, log_id, **options):
        ''' Retrieves spectral log datasets as a binary string

        :param log_id: obtained through calling 'get_spectrallog_data()'
        :param start_sample_no: retrieve sample numbers starting from this string e.g. '0'
        :param end_sample_no: retrieve sample numbers ending with this string e.g. '2'

        :returns: a binary text string
        '''
        in_opts = {}
        if 'start_sample_no' in options:
            in_opts.update({'startsampleno': options['start_sample_no']})
        if 'end_sample_no' in options:
            in_opts.update({'endsampleno': options['end_sample_no']})
        return self.svc.get_spectral_data(log_id, **in_opts)

    def get_profilometer_data(self, nvcl_id):
        ''' Retrieves a set of profilometer logs for a particular borehole

        :param nvcl_id: NVCL 'holeidentifier' parameter,
                        the 'nvcl_id' from each item retrieved from 'get_feature_list()' or 'get_nvcl_id_list()'

        :returns: a list of SimpleNamespace() objects with attributes:
                  log_id, log_name, sample_count, floats_per_sample,
                  min_val, max_val
        '''
        response_str = self.svc.get_dataset_collection(nvcl_id)
        if not response_str:
            return []
        root = clean_xml_parse(response_str)
        logid_list = []
        for child in root.findall('./*/ProfilometerLogs/ProfLog'):
            log_id = child.findtext('./logID', default='')
            log_name = child.findtext('./logName', default='')
            try:
                sample_count = int(child.findtext('./sampleCount', default=0))
            except ValueError:
                sample_count = 0.0
            try:
                floats_per_sample = float(child.findtext('./floatsPerSample', default=0.0))
            except ValueError:
                floats_per_sample = 0.0
            try:
                min_val = float(child.findtext('./minVal', default=0.0))
            except ValueError:
                min_val = 0.0
            try:
                max_val = float(child.findtext('./maxVal', default=0.0))
            except ValueError:
                max_val = 0.0
            logid_list.append(SimpleNamespace(log_id=log_id, log_name=log_name, sample_count=sample_count,
                              floats_per_sample=floats_per_sample, min_val=min_val, max_val=max_val))
        return logid_list

    def get_profilometer_datasets(self, proflog_id, **options):
        ''' Gets profilometer datasets in JSON format

        :param proflog_id: profilometer log id, retrieved using 'get_profilometer_data' API
        :param start_sample_no: retrieve sample numbers starting from this string e.g. '0'
        :param end_sample_no: retrieve sample numbers ending with this string e.g. '2'

        :returns: raw profilometer data as a list of 'SimpleNamespace' objects; keys are:  "sampleNo" & "floatprofdata"
                  returns an empty list upon error
        '''
        in_opts = {'outputformat': 'json'}
        if 'start_sample_no' in options:
            in_opts.update({'startsampleno': options['start_sample_no']})
        if 'end_sample_no' in options:
            in_opts.update({'endsampleno': options['end_sample_no']})
        prof_json = self.svc.get_prof_data(proflog_id, **in_opts)
        try:
            prof_obj = json.loads(prof_json)
        except json.decoder.JSONDecodeError:
            return []
        return [SimpleNamespace(**d) for d in prof_obj]

    def get_boreholes_list(self):
        ''' Returns a list of SimpleNamespace objects, extracted from WFS requests of boreholes. Fields are mostly taken from GeoSciML v4.1 Borehole View:

            'nvcl_id', 'identifier', 'name', 'description', 'purpose', 'status', 'drillingMethod', 'operator', 'driller', 'drillStartDate', 'drillEndDate', 'startPoint', 'inclinationType', 'href', 'boreholeMaterialCustodian', 'boreholeLength_m', 'elevation_m', 'elevation_srs', 'positionalAccuracy', 'source', 'x', 'y, 'z', 'parentBorehole_uri', 'metadata_uri', 'genericSymbolizer'

            NB:
                (1) Depending on the WFS, not all fields will have values
                (2) 'href' corresponds to 'gsmlp:identifier'
                (3) 'x', 'y', 'z' are x-coordinate, y-coordinate and elevation
                (4) 'nvcl_id' is the GML 'id', used as an id in the NVCL services
                (5) Use 'vars()' function to convert SimpleNamespace to a dict

            :returns: a list of SimpleNamespace whose fields correspond to a response from a WFS request of GeoSciML v4.1 BoreholeView
        '''
        return self.borehole_list

    def get_feature_list(self):
        ''' Returns a list of SimpleNamespace objects, extracted from WFS requests of boreholes. Fields are mostly taken from GeoSciML v4.1 Borehole View:

            'nvcl_id', 'identifier', 'name', 'description', 'purpose', 'status', 'drillingMethod', 'operator', 'driller', 'drillStartDate', 'drillEndDate', 'startPoint', 'inclinationType', 'href', 'boreholeMaterialCustodian', 'boreholeLength_m', 'elevation_m', 'elevation_srs', 'positionalAccuracy', 'source', 'x', 'y, 'z', 'parentBorehole_uri', 'metadata_uri', 'genericSymbolizer'

            NB:
                (1) Depending on the WFS, not all fields will have values
                (2) 'href' corresponds to 'gsmlp:identifier'
                (3) 'x', 'y', 'z' are x-coordinate, y-coordinate and elevation
                (4) 'nvcl_id' is the GML 'id', used as an id in the NVCL services

            :returns: a list of SimpleNamespace objects whose fields correspond to a response from a WFS request of GeoSciML v4.1 BoreholeView
        '''
        return self.borehole_list

    def get_nvcl_id_list(self):
        '''
        Returns a list of NVCL ids, can be used as input to other 'nvcl_kit' API
        calls e.g. get_spectrallog_data()

        :returns: a list of NVCL id strings
        '''
        return [bh.nvcl_id for bh in self.borehole_list]

    def filter_feat_list(self, nvcl_ids_only=False, case_sensitive=True, **kwargs):
        ''' Returns a list of borehole features given a filter parameter
            Filter parameters can be one of those returned by 'get_feature_list' e.g.

            new_list = filter_feat_list(name='ML006')

        :param kwargs: keyword arguments key is name searched for, val is a list of possible values or a single value
        :param nvcl_ids_only: if True will return a list of nvcl_id
        :param case_sensitive: if True, the filter will be case-sensitive

        :returns: a list of borehole features or empty list if unsuccessful
        '''
        for key, val in kwargs.items():
            val_list = val
            if not isinstance(val, list):
                val_list = [val]
            if case_sensitive:
                val_list = [str(v) for v in val_list]
                bh_list = [bh for bh in self.borehole_list if hasattr(bh, key) and str(getattr(bh, key)) in val_list]
            else:
                val_list = [str(v).lower() for v in val_list]
                bh_list = [bh for bh in self.borehole_list if hasattr(bh, key) and str(getattr(bh, key)).lower() in val_list]

            if not nvcl_ids_only:
                return bh_list
            else:
                return [bh.nvcl_id for bh in bh_list]

        return []
