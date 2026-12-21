from uscope.imagep.pipeline import CSImageProcessor
from uscope.imager.autofocus import Autofocus, AutofocusError
from uscope.threads import CommandThreadBase, SimpleThread
from uscope.imagep.util import find_qr_code_match

import traceback
from uscope.microscope import MicroscopeStop
import os.path


class ImageProcessingThreadBase(CommandThreadBase):
    """
    session: lets autofocus lower the camera resolution, see Autofocus
    """
    def __init__(self, microscope, session=None):
        super().__init__(microscope)
        self.session = session
        self.command_map = {
            "auto_focus": self._do_auto_focus,
            "process_image": self._do_process_image,
        }

        self.autofocus_running = False
        self.ip = None
        self.ip = CSImageProcessor(microscope=microscope)
        self.ip.start()
        # nothing to process => can try to shutdown before it starts
        self.ip.ready.wait(1.0)

    def shutdown_request(self, phase):
        # Stop requests first
        super().shutdown_request(phase)
        # Then lower level engine
        self.ip.shutdown_request(phase)

    def shutdown_join(self, timeout=3.0):
        # Stop requests first
        super().shutdown_join(timeout=timeout)
        # Then lower level engine
        self.ip.shutdown_join(timeout=timeout)

    def auto_focus(self, objective_config, block=False, done=None):
        j = {
            #"type": "auto_focus",
            "objective_config": objective_config,
        }
        self.command("auto_focus", j, block=block, done=done)

    def _do_auto_focus(self, j):
        try:
            self.autofocus_running = True
            af = Autofocus(
                self.microscope,
                move_absolute=self.microscope.motion_thread.move_absolute,
                pos=self.microscope.motion_thread.pos,
                imager=self.microscope.imager,
                kinematics=self.microscope.kinematics,
                log=self.log,
                session=self.session)
            af.coarse(j["objective_config"])
        except MicroscopeStop:
            self.log("Autofocus cancelled")
            raise
        # Expected outcome, not a thread crash. Callers still see it as an error
        except AutofocusError as e:
            self.log("Autofocus failed: %s" % (e, ))
            return e
        finally:
            self.autofocus_running = False

    def process_image(self, options, block=False, callback=None):
        # if "objective_config" not in options:
        #    options["objective_config"] = self.ac.objective_config()
        assert "objective_config" in options, options
        j = {
            #"type": "process_snapshot",
            "options": options,
        }
        self.command("process_image", j, block=block, callback=callback)

    # TODO: move more of this to the image processing thread
    # rotate, scaling
    def _do_process_image(self, j):
        options = j["options"]
        capim = options["captured_image"]

        # Scale, flip: done by SnapshotCSIP after flat field correction
        try:
            capim.image = self.ip.process_snapshot(capim.image,
                                                   options=options)
        except Exception as e:
            traceback.print_exc()
            self.log(f"WARNING; snapshot processing crashed: {e}")
            # Propagate to caller (via callback / block) rather than
            # returning None which crashes downstream
            raise

        if "save_filename" in options:
            if "qr_regex" in options:
                qr_match = find_qr_code_match(capim.image,
                                              options.get("qr_regex"))
                if qr_match:
                    base_name, ext = os.path.splitext(options["save_filename"])
                    save_filename = base_name + "_" + qr_match + ext
                    options["save_filename"] = save_filename
            kwargs = {}
            if "save_quality" in options:
                kwargs["quality"] = options["save_quality"]
            capim.save(options["save_filename"], **kwargs)
            capim.meta["save_filename"] = options["save_filename"]

        return capim


class SimpleImageProcessingThreadBase(ImageProcessingThreadBase,
                                      SimpleThread):
    def __init__(self, microscope, session=None):
        SimpleThread.__init__(self)
        ImageProcessingThreadBase.__init__(self, microscope, session=session)
