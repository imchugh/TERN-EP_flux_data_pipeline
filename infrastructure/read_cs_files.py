import struct
import os
import datetime as _dt
from operator import itemgetter

__author__ = 'spirro00'

def fp22float(fp2integer):
    inf, neginf, nan = 0x1fff, 0x9fff, 0x9ffe

    if fp2integer == inf:
        return float('inf')
    if fp2integer == neginf:
        return -float('inf')
    if fp2integer == nan:
        return float('NaN')

    mantissa, exponent = fp2integer & 0x1fff, (fp2integer & 0x6000) >> 13
    floatvalue = mantissa * 10 ** (-1. * exponent)
    if fp2integer & 0x8000:
        floatvalue *= -1
    return floatvalue


def read_cs_formats(csformat):
    pyformat = []
    knownformats = {'FP2': '>H', 'IEEE4': 'f', 'IEEE4B': '>f',
                    'UINT2': '>H', 'INT4': '>i', 'UINT4': '>L',
                    'String': 's', 'Boolean': '?', 'Bool8': '8?',
                    'LONG': 'l', 'ULONG': '>L', 'BOOL': '?'}
    for _ in csformat:
        if _.startswith('ASCII'):
            n_string = _.replace(')', '')
            n_string = n_string.split(sep = '(')
            pyformat.append(f'{n_string[1]}s')
        elif _ in knownformats:
            pyformat.append(knownformats[_])
        else:
            print(
                (
                    (
                        (
                            f'Warning: The format code {_}'
                            + ' is not known \n'
                            + 'please adapt the known formats (a dictionary)'
                        )
                        + 'This is done by the correct identifier from '
                    )
                    + 'https://docs.python.org/3.5/library/struct.html'
                )
            )


    return pyformat


def read_cs_files(filename, forcedatetime=False,
                  bycol=True, quiet=True, metaonly=False,**kwargs):
    with open(filename, mode = 'rb') as file_obj:
        firstline = file_obj.readline().rstrip().decode().split(sep = ',')
        firstline = [i.replace('"', '') for i in firstline]
        filetype = firstline[0]
        if '<?xml' in firstline[0]:
            # we have an xml file, and the campbell scientific xml version is given on line 2
            # shorthand is csixml
            firstline = file_obj.readline().rstrip().decode().split(sep = ',')
            firstline = [i.replace('"', '') for i in firstline]
            csixml = firstline[0][1:-1].split(' ')
            if csixml[0] != 'csixml':
                if not quiet:
                    print('Filecontent indicated XML but apparently it\'s not a csixml file')
                return False, False
            else:
                csixmlversion = float(csixml[1].split('=')[-1])
                if csixmlversion > 1.0:
                    print(
                        f'This reader has been written for CSIXML version 1.0, but the version is {csixmlversion}'
                    )

                filetype = csixml[0].upper()
        else:
            file_obj.seek(0)

        if not quiet:
            print('reading header and determening filetype')

        if filetype not in ['TOA5', 'TOB1', 'TOB3', 'CSIXML']:
            if not quiet:
                print('Neither TOA5,TOB1, TOB3 not CSIXML-File')
            return False, False

        meta = read_cs_meta(file_obj, filetype)
        if metaonly:
            return meta
        if not quiet:
            print(f'Reading the file {filename}')

        if not quiet:
            print(f'{filename} is a {filetype}-File')
        if filetype == 'TOA5':
            data = read_cs_toa5(file_obj,
                                bycol = bycol, forcedatetime = forcedatetime, **kwargs)

        if filetype == 'TOB1':
            data = read_cs_tob1(file_obj, meta, **kwargs)

            # Seconds / microseconds are in the raw headers, but we have
            # converted to a TIMESTAMP, so update the headers to reflect this
            add_list = ['', 'TIMESTAMP', 'TS', '', 'DATETIME']
            for i in range(1,5):
                meta[i] = meta[i][2:]
                meta[i].insert(0, add_list[i])

        if filetype == 'TOB3':
            data = read_cs_tob3(file_obj, meta, quiet = quiet, **kwargs)
            # have to insert the timestamp and recordnumber into the meta
            meta[2].insert(0, 'RECORD'), meta[2].insert(0, 'TIMESTAMP')

            # units
            meta[3].insert(0, 'RN'), meta[3].insert(0, 'TS')

            # sampled as what
            meta[4].insert(0, ' '), meta[4].insert(0, ' ')

            # corresponding units
            meta[5].insert(0, 'ULONG'), meta[5].insert(0, 'DATETIME')

        if filetype == 'CSIXML':
            data = read_cs_csixml(file_obj, bycol=bycol,
                                  forcedatetime = forcedatetime,**kwargs)

        return data, meta


def read_cs_meta(file_obj, filetype):

    filetypes = {'TOA5': 4,
                 'TOB1': 5,
                 'TOB3': 6,
                 'CSIXML': -1,  # CSIXML is special insofar as it has "unlimited" number of headerlines
                 }
    metalines = filetypes.get(filetype, 0)
    if metalines >= 0:
        meta = [
            file_obj.readline().rstrip().decode().split(sep=',')
            for _ in range(metalines)
        ]

    elif filetype == 'CSIXML':
        import xml.etree.ElementTree as ET

        # there needs to be a opening statement like <head>
        tree = ET.parse(file_obj.name)
        root = tree.getroot()

        # we will need a nested list
        meta = [[i.text for i in root.getchildren()[0][0]]]

        # these are by default process name type, but we'd like them as name process type..
        metakeys = sorted(root.getchildren()[0][1][0].keys())

        meta.extend(
            [i.attrib[metakeys[line]] for i in root.getchildren()[0][1]]
            for line in range(len(metakeys))
        )

        # to adapt this type of file to the rest (so everything gives the same format)
        # we here add the Timestamp and Record to the meta header
        meta[1] = ['TIMESTAMP', 'RECORD',] + meta[1]
        meta[2] = [' ', ' ',] + meta[2]
        meta[3] = ['DATETIME', 'ULONG',] + meta[3]

    else:
        print('Here can follow other filetype headers..')

    for i, ii in enumerate(meta):
        meta[i] = [j.replace('"', '') for j in ii]
    return meta


def read_cs_convert_tob3_daterec(seconds):  # , milliseconds):
    # print(seconds)
    td = _dt.timedelta(seconds = seconds)  # ,milliseconds=milliseconds)
    basedate = _dt.datetime(year = 1990,
                            month = 1, day = 1, hour = 0,
                            second = 0, microsecond = 0)
    return basedate + td


def read_cs_convert_tob1_daterec(daterec):

    basedate = _dt.datetime(year = 1990, month = 1, day = 1, hour = 0)
    date = (daterec[0] + daterec[1] / 10 ** 9) / (24 * 3600)
    td = _dt.timedelta(seconds = daterec[0],
                       microseconds = daterec[1] / 10 ** 3)
    date = [basedate + td]
    date.extend(iter(daterec[2:]))
    return date


def read_cs_csixml(file_obj, bycol=True, forcedatetime=False, guesstype=False):
    import xml.etree.ElementTree as ET
    # there needs to be a opening statement like <head>
    tree = ET.parse(file_obj.name)
    root = tree.getroot()
    # we will need a nested list for the data
    # [1] contains the data
    data = []
    for record in root.getchildren()[1]:

        # the timestamp and recordnumber are in the xml tags
        entry = [record.attrib['time'], int(record.attrib['no']), ]

        # but the "float" numbers are in the text tag
        entry += [rec.text for rec in record]

        data.append(entry)

    if bycol:
        data = list(map(list, zip(*data)))

    if forcedatetime:
        tf = '%Y-%m-%dT%H:%M:%S'

        # account for float seconds, which may not be with . on every line
        ftf = ['', '.%f']

        if bycol:
            data[0] = [_dt.datetime.strptime(_, tf + ftf['.' in _]) for _ in data[0]]
        else:
            for datum in data:
                datum[0] = _dt.datetime.strptime(datum[0], tf + ftf['.' in datum[0]])



    if guesstype:
        for i in range(len(data[1:])):
            data[i + 1] = [float(j) if j.isdigit() else j for j in data[i + 1]]

    return data


def read_cs_toa5(file_obj,
                 forcedatetime=False,
                 bycol=True,
                 guesstype=False,
                 **kwargs):
    data = [i.rstrip().decode().replace('"', '').split(sep = ',') for i in file_obj]

    if bycol:
        data = list(map(list, zip(*data)))

    if forcedatetime:
        tf = '%Y-%m-%d %H:%M:%S'

        # account for float seconds, which may not be with . on every line
        ftf = ['', '.%f']

        if bycol:
            data[0] = [_dt.datetime.strptime(_, tf + ftf['.' in _]) for _ in data[0]]
        else:
            for i in range(len(data)):
                data[i][0] = _dt.datetime.strptime(data[i][0], tf + ftf['.' in data[i][0]])


        data[0] = [_dt.datetime.strptime(_, tf + ftf['.' in _]) for _ in data[0]]

    if guesstype:
        for i in range(len(data[1:])):
            data[i + 1] = [float(j) if j.isdigit() else j for j in data[i + 1]]

    return data


def read_cs_tob1(file_obj, meta,
                 bycol=True,
                 **kwargs):
    csformat = meta[-1]
    pyformat = read_cs_formats(csformat)

    # Hack in here accounting for endianness of TOB1 - don't know if this
    # changed, but dates only work as little endian. This is the opposite of
    # TOB3 (big endian)!!!
    pyformat = ['<L' if fmt == '>L' else fmt for fmt in pyformat]

    #    print(csformat)
    subrecsizes = sum(struct.Struct(i).size for i in pyformat)
    recbegin = file_obj.tell()
    n_rec_total = (os.path.getsize(file_obj.name) - recbegin) / subrecsizes
    data = []
    for _ in range(int(n_rec_total)):
        tempdata = []
        for ii in pyformat:
            nbyte = struct.Struct(ii).size
            if ii == 'L':
                ii = '>L'
            tdata = struct.unpack_from(ii, file_obj.read(nbyte))[0]
            if ii == '>H':
                tdata = fp22float(tdata)
            tempdata.append(tdata)
        data.append(list(tempdata))
    for i, ii in enumerate(data):
        data[i] = read_cs_convert_tob1_daterec(ii)
    if bycol:
        data = list(map(list, zip(*data)))
    return data


def read_cs_tob3(file_obj, meta,
                 quiet=True,
                 bycol=True,
                 **kwargs
                 ):
    csformat = meta[-1]
    pyformat = read_cs_formats(csformat)

    # account for system (since the hdr is of longs of size)
    fhdrformats = ['L', 'l', 'i', 'I']
    for _ in fhdrformats:
        if struct.Struct(3 * _).size == 12:
            hdrformat = _
    fhdr, ffoot = 3 * hdrformat, 'HH'

    fhdrsize, ffootsize = struct.Struct(fhdr).size, struct.Struct(ffoot).size
    # the variables are taken from "Campbell Scientific Data File Formats"
    # by Jon Trauntvein, Thursday 13 February, 2002 Version 1.1.1.10
    tablename = meta[1][0]
    framesize = meta[1][2]  # size in bytes including frameheader and framefooter
    tablesize = meta[1][3]  # Intended table size

    ######## IMPORTANT FRAME VALIDATION #######
    # validation stamp, IMPORTANT
    validation = [int(meta[1][4])]
    # extend validation stamp, IMPORTANT
    validation.append(2 ** 16 - 1 - validation[0])

    frametimeresolution = meta[1][5]
    # since only the whole frame has a timestamp, this is the delta time for subrecs
    frameresolution = int(meta[1][1].split(sep = ' ')[0])
    multiplier = meta[1][1].split(sep = ' ')[1]

    # len > 3 gives us a scaling factor for the rest of the string
    if multiplier[0].isalpha():
        if multiplier.__len__() > 3:
            multiplier_scale_dict = {'U': 10 ** 6, 'M': 10 ** 3}
            if multiplier[0] in multiplier_scale_dict:
                prescale = multiplier_scale_dict[multiplier[0]]
                multiplier = multiplier[1:]
            else:
                print('warning, length indicates a multiplier_scale (',
                      multiplier[0],
                      '), but none found',
                      )
                prescale = 1. ** 0
        else:
            if not quiet:
                print('No multiplier_scale found')
                print('Abbreviation is only 3 letters long')
            prescale = 1. ** 0

        # should be expanded for the corrsponding amount of seconds in the mulitpliert
        time_abbr_dict = {'MIN': 60., 'SEC': 1.}
        if multiplier in time_abbr_dict:
            multiplier = prescale / time_abbr_dict[multiplier]
        else:
            multiplier = prescale / time_abbr_dict['SEC']
            print('warning, time abbreviation could not be found')
            print('Defaulting to seconds')
    else:
        print('warning, multiplier may not be correctly parsed and is set to 1')
        multiplier = 1 ** 0

    subrec_step = frameresolution / multiplier
    scale = frametimeresolution[3:].rstrip('sec')

    nscale = int(scale[:-1])
    if scale[-1].isalpha():
        if scale[-1] == 'U': scalefac = 10 ** 6
        if scale[-1] == 'M': scalefac = 10 ** 3
    else:
        scalefac = 1 ** 0
    subrec_scale = nscale / scalefac

    subrecsizes = sum(struct.Struct(i).size for i in pyformat)
    n_rec_frame = (int(framesize) - struct.Struct(fhdr + ffoot).size) // subrecsizes
    basestruct = struct.Struct(fhdr + ffoot).size + subrecsizes * n_rec_frame
    recbegin = file_obj.tell()
    filesize = os.path.getsize(file_obj.name)
    n_rec_total = (filesize - recbegin) / basestruct

    seconds, millisecs, recordnumber = [], [], []
    rec, recfoot, rechdr, timerec = [], [], [], []
    framecnt = 0

    # Local fix (2026-12-02), departing from upstream. The frame loop used
    # to stop one frame early, so every file's final frame was dropped, and
    # it mis-parsed part-filled frames, losing records and shifting later
    # values onto the wrong timestamps. Frames are now walked by position
    # until less than a whole frame remains.
    #
    # A frame's footer is 16 bits of flags/offset plus the validation stamp.
    # With the M flag (0x8000) clear the frame is one block of records under
    # the frame header. With M set, the frame holds one or more minor frames,
    # each [header][records][footer], whose footer's low 11 bits give that
    # minor frame's size in bytes; they are found by walking back from the
    # frame's end. Minor frames flagged E (0x4000) are empty filler. Each
    # minor frame's own header carries its timestamp and first record number
    # (they need not continue the previous minor frame's spacing). Checked on
    # CR1000X, CR6 and CR3000 files; fluxtools/record_index.py does the same.
    framelen = int(framesize)
    framestart = recbegin
    while filesize - framestart >= framelen:

        file_obj.seek(framestart)
        frame = file_obj.read(framelen)
        thisframe = framestart
        framestart += framelen
        framecnt += 1

        x = struct.unpack_from(ffoot, frame, framelen - ffootsize)
        if x[1] not in validation:
            continue

        if not x[0] & 0x8000:
            blocks = [(0, framelen)]
        else:
            blocks = []
            end = framelen
            while end > 0:
                y = struct.unpack_from(ffoot, frame, end - ffootsize)
                size = y[0] & 0x07FF
                if y[1] not in validation or not y[0] & 0x8000 or not size or size > end:
                    break
                if not y[0] & 0x4000:
                    blocks.append((end - size, size))
                end -= size
            blocks.reverse()

        for blockstart, blocksize in blocks:
            hdr = struct.unpack_from(fhdr, frame, blockstart)
            rechdr.append(hdr)
            n_block_rec = min((blocksize - fhdrsize - ffootsize) // subrecsizes, n_rec_frame)
            if n_block_rec <= 0:
                continue
            file_obj.seek(thisframe + blockstart + fhdrsize)
            for _ in range(n_block_rec):
                temprec = []
                for iii in pyformat:
                    one_record = struct.unpack_from(iii, file_obj.read(struct.Struct(iii).size))[0]
                    if iii[-1] == 's':
                        one_record = one_record.decode('unicode_escape')
                    if iii == '>H':
                        one_record = fp22float(one_record)
                    temprec.append(one_record)
                rec.append(temprec)
            recordnumber.extend(range(hdr[2], hdr[2] + n_block_rec))
            seconds.extend(
                hdr[0] + (i * subrec_step + subrec_scale * hdr[1]) for i in
                range(n_block_rec))
    timestamp = [
        read_cs_convert_tob3_daterec(seconds[ii])
        for ii, i in enumerate(seconds)
    ]

    for i, ii in enumerate(rec):
        rec[i].insert(0, recordnumber[i])
        rec[i].insert(0, timestamp[i])

    rec.sort(key = itemgetter(1))
    if bycol:
        rec = list(map(list, zip(*rec)))

    return rec
